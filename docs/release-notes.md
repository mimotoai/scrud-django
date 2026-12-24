# Change Log

## 0.23.0

Workflow flows shared through roles (#70): a `WorkflowPolicy` in the new
domain form, identified by a URN, governs any number of types in any number
of contexts through the `scrud_workflow` grants that name it. Every stored
policy, settings default and grant without `policy` behaves as before. Run
`migrate`: `scrud_django.0011_resource_urn` adds the `Resource.urn` column
and gives every stored `WorkflowPolicy` a generated URN, and, where the
outbox app is installed, `scrud_django_outbox.0004_outboxevent_flow_transitions`
adds `OutboxEvent.flow_transitions`. See the README, "Workflow flows shared
through roles", and "Breaking changes" for `ContextDecision.policy`.
Before running it:

* it gives every stored `WorkflowPolicy` a new `etag` and `modified_at`
  (it writes the URN into each policy's content), so a client's cached
  `If-Match` for a policy gets a 412 after the upgrade: read the policy
  again before writing it;
* it adds the column with a `UNIQUE` constraint to the resource table,
  every resource's: on PostgreSQL the `ALTER TABLE` builds the unique
  index under an `ACCESS EXCLUSIVE` lock on the table (and a second,
  `varchar_pattern_ops` index after it, under a lock that blocks writes);
  on MySQL and MariaDB the `ADD COLUMN ... UNIQUE` may rebuild the table.
  On a large resource table, plan a maintenance window.

Transition requirements (#73): a transition may carry `requires`, a list of
conditions, each with a message, that the content of the move must meet. A
write that does not is a 400 `workflow-requirement-unmet` giving the
messages. Additive, with no migration: a policy without `requires` requires
nothing. One behaviour changes, under a flow a grant names, where no
type-bound policy applies in the context, no other grant allows the write and
no narrowing check refuses it: a writer who may act from the prior state and
proposes content in no state of the flow (or in several), or no transition of
it, gets a 400 `workflow-transition-invalid` where the answer was a 403. See
the README, "Transition requirements" and "Workflow flows shared through
roles", and "Breaking changes" for that change and for a stored transition
that already has a `requires` key.

### Added

* **Transition requirements** (#73). `requires` on a transition: a list of
  objects with `if` (a CEL condition over the content to be stored, as a
  state condition is), `message` (a non-empty string) and, optionally, `name`
  (unique within the transition), in type-bound policies, revisions, flows and
  settings defaults; an `if` calling a function the workflow's CEL
  environment lacks (such as `changed`) is refused. A type-bound policy's
  bind every writer but a superuser;
  a flow's bind those writing through a grant naming it, not a plain-grant
  writer. An undecidable one is unmet and logged. They are asked after
  authorization, and never by `may_act` or `my-work`. The new problem,
  `workflow-requirement-unmet`
  (`scrud_django.exceptions.WorkflowRequirementUnmetError`, not a
  `WorkflowTransitionError` subclass), lists them in `unmet`. `W005`, `W022`
  and the adoption warning also report a requirement reading a property the
  schema lacks.
* **The domain form of `WorkflowPolicy`** (#70): a `domain` (type IRIs,
  including an app's own model's governed IRI, and type family prefixes; a
  family entry covers types added to it later) in place of
  `resource_type`, its states in revisions drafted and adopted as the
  revisioned form's. Any number of them may share a type and a context; the
  type-bound lookup never finds one. Its `rbac_context` is where it is
  administered, not where it applies.
* **Workflow policy URNs.** Every `WorkflowPolicy` has a `urn`,
  `urn:scrud:workflow:<authority>:<name>` (the authority rule is
  provisional, follow-up `workflow-urn-authority`), supplied on POST or
  generated (`urn:scrud:workflow:uuid:<uuid4>`), kept by a PUT that leaves
  it out, and mirrored into the unique column `Resource.urn`. A malformed
  URN, or a PUT changing it, is a 400; one another resource has is a 409,
  `resource-urn-taken` (`scrud_django.exceptions.ResourceUrnTakenError`).
  `StoredPolicyReference.urn` gives a policy reference's URN.
* **Grants naming a flow.** A `scrud_workflow` condition's optional
  `policy` (a URN, or a relative URI of a `workflow-policies` detail route
  on any API or version) draws the grant's transitions from that flow's
  adopted revision, its `when` reading `prior_states` and `transition`
  under the flow; with `policy`, `"authorized_transitions": ["*"]` lists
  every transition of the flow. A reference that does not resolve to a
  domain-form policy covering the type with an adopted revision allows
  nothing. A write's flows are the writer's (their role assignments and
  the settings defaults); superusers have none. A context's type-bound
  policy still refuses an invalid write, and a plain grant is restricted
  by no flow. A refusal's `reasons` name the flows tried, to a writer who
  may read them.
* **Flows in decisions, events, actions and moves.**
  `ContextDecision.flows` (`scrud_django.core.decisions.FlowTransition`:
  `urn`, `revision`, `transition`, `entered`), recorded for each of the
  writer's flows under which the write is valid, and `flows_only` entries
  for contexts no type-bound policy decides; `OutboxEvent.flow_transitions`;
  action rules fire for a flow's transitions and states (one run per
  source), their `trigger` naming `workflow` and `revision`, and a flow's
  run is judged at send time under that flow; `Move.policy` and the
  `my-work` exits' `policy` (the flow's URN, `None` under the type-bound
  policy).
* **Adopting a flow's revision** is checked for stranded instances in every
  context a role naming it is assigned in (every context when a settings
  default, or a role assigned in `"*"`, names it), for every type in its
  domain at the time; the 409's `stranded` entries also name their `type`
  and `context`. Role writes are not checked (follow-up
  `flow-role-write-tooling`). Deleting a flow a stored role names is a 409,
  `workflow-policy-in-use`, naming the roles.
* **`scrud_django.W022`**, a database Warning: a state condition of a flow's
  adopted revision reads a top-level property the JSON Schema of a type in
  its domain does not define (also logged at WARNING on
  `scrud_django.workflow` when an adoption, or a PUT changing the domain,
  causes it). **`scrud_django.W023`**, a database Warning: a stored role's
  `scrud_workflow` grant whose `policy` is malformed (`null` included: it
  allows nothing), names no policy, a type-bound one, or one whose domain
  does not cover the grant's type.

### Breaking changes

* **A write no valid transition under a flow is a 400 for whoever may act**
  (#73). Under a flow a grant names, where no type-bound policy applies in
  the context, no other grant allows the write and no narrowing check (DRF's
  `IsAuthorized`, a type's `TypeOptions.checks`) refuses it, a writer who may
  act from the prior state under the flow (a grant naming it lists a
  transition from that state, or `__INITIALIZE__` for a create or a move
  in, whose `when` holds) and proposes content in no state of it, in
  several, or no transition of it, gets a 400 `workflow-transition-invalid`
  whose `reasons` name those flows (or the hidden form of it, for an update
  of a resource they may not read), where the answer was a 403. A client
  telling a refusal by its status sees the change; anyone else still gets
  the 403.
* **A `requires` key on a transition is now read** (#73). It was ignored: a
  stored policy, revision or settings default whose transition already has a
  `requires` key that is not a valid list of requirements (or whose `if`
  calls a function the workflow's CEL environment lacks) now fails to
  compile (the writes it decides fail with a 500; `manage.py check --database
  <alias>` reports a stored one, `scrud_django.E005`, a default
  `scrud_django.E001`). Fix or remove that key. A revision cannot be changed:
  draft a corrected one and adopt it.
* **`ContextDecision.policy` may be `None`** (#70): in deployments using
  workflow flows, a decision has an entry for a context no type-bound policy
  decides when the writer's flows record a transition there
  (`ContextDecision.flows_only`), with `policy`, `transition` and `error`
  all `None`. A `scrud_post_save` receiver or `on_save` action that reads
  `entry.policy` (or assumes an entry has a transition or an error) for
  every entry of `decision.contexts` must skip those entries.
  `WorkflowDecision.transitions`, `transition_data` and `transition_error`
  read the type-bound entries only, as before.

### Changed

* **Every `WorkflowPolicy` carries a `urn`** (#70): one created without it
  gets a generated one, so a policy's representation, and its content as
  receivers and the outbox see it, has a `urn` key it did not have.
* **The `WorkflowPolicy` JSON Schema** requires `resource_type` or `domain`
  (it required `resource_type`), and describes `domain` and `urn`.
* **`scrud_django.W018`** is no longer said for a context where a role
  assigned there (or in `"*"`), or a settings default, names a flow
  covering the action policy's type, and its message says so.
* **`Move`** has a fifth field, `policy` (default `None`): `Move(name,
  from_state, to_state, answer)` still builds the same move, and moves
  under the type-bound policy compare equal as before. `my-work` exits
  have a `policy` key.

### Deprecated

* **The haystack search adapter's removal moves to 0.24.0.** `scrud_django.search`
  and the `search` extra, deprecated in 0.22.0, were to be removed in 0.23.0;
  they are still here, and are now removed in 0.24.0. Their warnings, and
  `scrud_django.W020` and `W021`, say 0.24.0. See the README, "Search
  (deprecated)".

## 0.22.0

Workflow policies with names, revisions and explicit adoption (#62). A
policy stored today is in effect as before, and edits of it that pass
today's checks are accepted as before, with these exceptions:

* a legacy policy that has revisions cannot change its `resource_type` or
  `rbac_context` (400);
* a legacy body missing some of `initial_states`, `states` and
  `transitions` (none of them included, when it has no `name`, `adopted`
  or `last_revision` either) is refused with a 400
  `workflow-policy-invalid` naming the missing fields, where the JSON
  Schema refused it before (a 400 `json-invalid`): the schema now requires
  only `resource_type`;
* a policy stored past the API before #62 with a `name` and no state
  fields, an empty policy refusing every write of its type in its context
  until now, is read as revisioned with nothing adopted (the type's
  settings default applies there, or no workflow); it cannot be told apart
  from a revisioned policy, so no check reports it: draft a revision
  holding its states and adopt it (a revisioned policy cannot be PUT back
  into the legacy form);
* see "Breaking changes" for `serialized_policy_save`, `save_checked`'s
  `serialize` and `validate_policy_write`.

Action policies (#63): stored rules that email the people a workflow change
concerns, for any type, a family's runtime types included, recorded in the
write's transaction and sent through the outbox. Additive: projects without
`scrud_django.outbox` see nothing new; with it, run `migrate` (the outbox
app's `0003_actionrun_actiondelivery`).

### Added

* **Revisioned workflow policies.** A `WorkflowPolicy` without
  `initial_states`, `states` and `transitions` is in the revisioned form: a
  `name`, its states in immutable `WorkflowPolicyRevision` resources (a new
  built-in type, `workflow-policy-revisions/`, served by ninja and DRF), and
  `adopted`, the number of the revision in effect (none: the type's settings
  default applies). A revision is drafted by a POST whose `revision` is the
  policy's `last_revision + 1` (server-owned: a policy PUT sends it as
  stored), can never be changed (a PUT is a 400), and cannot be deleted
  while adopted (409, `workflow-policy-revision-in-use`); a policy with
  revisions cannot be deleted (409, `workflow-policy-in-use`); a revisioned
  policy, or one that has revisions, cannot change its `resource_type` or
  `rbac_context`. See the README, "Policy revisions and adoption".
* **A policy without state fields takes no draft.** A revision cannot be
  drafted for a policy stored past the API in neither form: one missing some
  of `initial_states`, `states` and `transitions`, or all of them with none
  of `name`, `adopted` and `last_revision` (400 `workflow-policy-invalid`,
  naming the missing fields). Recording its `last_revision` would make one
  with no state fields revisioned, adopting nothing, in place of the empty
  policy refusing every write. PUT it, in either form, first.
* **Adoption** is a PUT of the policy changing `adopted`, or converting a
  legacy policy into the revisioned form. It is refused (409,
  `workflow-policy-revision-stranded`, listing up to 100 of them and
  counting all) when a resource of the policy's type in its context, or a
  row of an app's own model governed under it (read on the database the
  model is written on, its rows locked until the adoption commits; the two
  databases do not commit atomically, follow-up
  `adoption-cross-database-commit`), would be in no state or in several of
  what it puts in effect, superusers included. From its commit the write
  check, `may_act`, `actionable` and `my-work` follow the adopted revision.
  Drafting needs `http.POST` on `WorkflowPolicyRevision`, adopting
  `http.PUT` on `WorkflowPolicy`: two grants a role may hold apart.
* **Workflow errors under a revisioned policy name the revision** (the
  problem's `revision`, and its message), and show the policy's states only
  to a writer who may read both the policy and the adopted revision.
* **`scrud_django.E021`**, an Error: a revisioned policy whose `adopted`
  names none of its own revisions in its context (stored past the API).
  **`scrud_django.E005`** also reports a stored revision whose state fields
  do not pass the policy checks.
* **`scrud_django.W015`**, a Warning: a stored legacy policy lacking some of
  `initial_states`, `states` and `transitions` (stored past the API; one
  with none of them and none of the revisioned form's `name`, `adopted` and
  `last_revision` included), which a write through the API needs. Such a
  policy is in effect as stored and fails closed, a missing field read as
  empty, as before (none of them: an empty policy refusing every write of
  its type in its context); nothing reported it before. A Warning, it does
  not fail `manage.py check` or `migrate`.
* **Action policies** (#63). Where the outbox app is installed, an
  `ActionPolicy` resource (a new type,
  `http://api.openteams.com/json-ld/ActionPolicy`, `action-policies/`,
  served by every ninja `api()` unless `api(..., action_policies=False)`,
  and by `scrud_django.drf.urls`) names one type in one context and rules
  triggered by a transition or by entering a state (or any state) under
  the workflow policy that decided the write. Each triggered rule is stored
  as an `ActionRun` in the write's transaction; `send_actions` and
  `manage.py scrud_outbox_send` send it later under a lease, deciding the
  recipients then from the instance as it is (a run for a state the
  instance has left is skipped), to recipients who may GET it (and, with
  `only_if_may_act`, may move it on), each shown the instance as their GET
  returns it (the type's `read_view`), at least once per recipient
  (`ActionDelivery`); an attempt is counted when a run's work starts (not
  when it is claimed), so a run whose sender crashes or hangs while working
  it fails after `ACTION_MAX_ATTEMPTS`, and a run claimed and never worked
  keeps its attempts. A malformed policy is
  a 400, `action-policy-invalid`. The `email` kind renders `subject` and
  `body` Django templates (no loaders, no autoescape; `{% debug %}`,
  `{% include %}` and `{% extends %}` refused) and mails the user's
  address from `DEFAULT_FROM_EMAIL` (set `EMAIL_TIMEOUT`). Writes of `ActionPolicy` are
  administrative grants. See the README, "Action policies".
* **`SCRUD_OUTBOX` keys** `BASE_URL` (the sender's links and hooks),
  `API_VERSION` (the API whose GET checks and links the sender uses),
  `ACTION_KINDS` (default `{"email": "scrud_django.outbox.kinds.EmailKind"}`),
  `ACTION_MAX_ATTEMPTS` (default 5) and `ACTION_LEASE` (seconds, default 300).
* **`scrud_outbox_send --actions-only` and `--events-only`.**
* **`scrud_django.E022`** (a malformed `ACTION_KINDS`, `ACTION_MAX_ATTEMPTS`,
  `ACTION_LEASE` or `BASE_URL`) and **`E023`** (an `API_VERSION` naming no
  routed version), Errors; database Warnings **`W016`** (a stored policy's
  rule names a kind `ACTION_KINDS` lacks), **`W017`** (its `resource_type` is
  not registered), **`W018`** (no workflow policy is in effect for its type in
  its context: it never fires) and **`W019`** (policies are stored and
  `BASE_URL` is unset).
* **`scrud_django.core.urls.type_routed`**: whether `type_reverse` would find
  a type's route, asked without logging at ERROR.

### Breaking changes

* **A DRF view overriding `serialized_policy_save`** (of
  `scrud_django.drf.mixins.ResourceViewMixin`) is now called with the
  keyword argument `prior=` (the content the write replaces), and for
  `WorkflowPolicyRevision` writes as well as `WorkflowPolicy` ones: accept
  it and pass it on (`super().serialized_policy_save(save, db, prior=prior)`),
  or the write fails with a `TypeError`.
* **A `serialize` callable passed to `scrud_django.core.writes.save_checked`**
  is likewise called with `prior=` (the content `instance` had before the
  save), and for `WorkflowPolicyRevision` saves as well as `WorkflowPolicy`
  ones.
* **`scrud_django.core.workflow.validate_policy_write(body, stored_pk,
  stored)`** takes the stored content as a required third argument (`None`
  with `stored_pk` `None` for a create): a two-argument call is a
  `TypeError`, rather than checking a PUT as a create.

### Changed

* **The `scrud_django.W007` warning of the stored-policy checks** names
  them as "scrud_django.E002, E003, E005, E021, W001 and W015".
* **`manage.py scrud_outbox_send`** sends action runs first, then events,
  printing a count for each. Settings keep working unchanged: a set
  `SCRUD_OUTBOX["DELIVER"]` still sends the stored events whatever `TYPES`
  records, and a missing or unimportable `DELIVER` is still a
  `CommandError` before anything is sent while `TYPES` records something
  (and now with `--events-only` too). Only with no `TYPES` and no
  `DELIVER` does it send action runs alone, needing neither.
* **`scrud_django.W010`** says that no write *events* are recorded, and that
  action policies run regardless.
* **Where the outbox app is installed, every API serves `action-policies`**
  (unless `api(..., action_policies=False)`): its services catalog, and any
  list of the types it serves, include it.

### Deprecated

* **The haystack adapter** (`scrud_django.search`,
  `scrud_django.search_indexes`, the `search` extra) is deprecated in 0.22.0
  and will be removed in 0.23.0. scrud never queries its index. Using it warns:
  a `DeprecationWarning` once a process for each of the processor and
  `ResourceIndex` (Python's default filters hide it unless it is attributed to
  `__main__`), the system check `scrud_django.W020` while
  `HAYSTACK_SIGNAL_PROCESSOR` names scrud's processor, and `scrud_django.W021`
  while haystack is installed and a `HAYSTACK_CONNECTIONS` entry does not list
  `ResourceIndex` in `EXCLUDED_INDEXES`. If you do not query resources through
  haystack: if `HAYSTACK_SIGNAL_PROCESSOR` names
  `scrud_django.search.OnCommitSignalProcessor`, remove it, which stops all
  signal-driven indexing, your own models' too; if they need it, set haystack's
  `RealtimeSignalProcessor` (indexes inside the write) or your own processor (a
  project already on another processor keeps it; one that subclasses
  `scrud_django.search.OnCommitSignalProcessor` is still scrud's adapter, which
  no check detects and 0.23.0 will fail to import: base it on haystack's
  `BaseSignalProcessor` or `RealtimeSignalProcessor`, or on a copy). If you
  keep haystack for your own models, also add `"EXCLUDED_INDEXES":
  ["scrud_django.search_indexes.ResourceIndex"]` to each `HAYSTACK_CONNECTIONS`
  entry, as `update_index` and `rebuild_index` still index resources through
  `ResourceIndex` otherwise (haystack builds it whenever it loads its indexes).
  If nothing else uses haystack, also remove `haystack` from `INSTALLED_APPS`,
  `HAYSTACK_CONNECTIONS` and the `search` extra, as an `INSTALLED_APPS` naming
  haystack fails at startup once 0.23.0 drops the extra, unless django-haystack
  is installed some other way. If you query the index, copy the adapter first
  (the exclusion or removal alone silently stops resource search): depend on
  django-haystack directly, put the copy in a `search_indexes.py` of one of
  your installed apps, point `HAYSTACK_SIGNAL_PROCESSOR` at its processor,
  remove its `warn_deprecated(...)` calls, its `warn_deprecated` function and
  `_WARNED`, its `warnings` import, and its imports of `scrud_django.search`
  and `scrud_django.search_deprecation` (the copied `ResourceIndex.__init__`
  that then only calls `super().__init__()` can go too), make its `.models`
  and `.utils` imports absolute (`scrud_django.models`, `scrud_django.utils`),
  and, until you upgrade, add the `EXCLUDED_INDEXES` entry to each
  `HAYSTACK_CONNECTIONS` entry. Without it haystack raises `ImproperlyConfigured` ("has more than one
  'SearchIndex" handling the model) when it first loads its indexes: Django
  starts and `manage.py check` passes, but a save while a signal processor is
  connected fails, as do `update_index` and a query, and `migrate` on any
  database with a migration to apply (recording it is a save; the database can
  be left partly migrated). Indexing policies (`indexing-policies/`,
  `indexing_policy_func`) are read only by the adapter (or your copy of it) and
  have no effect once it is removed. A database-backed `SearchDocument` is
  planned (#67), not in this release. scrud's own test run no longer writes a
  search index (#71).

## 0.21.0

Requires django-scoped-rbac 0.14.0.

### Changed

* **django-scoped-rbac 0.14.0 or later**, whose policy engine runs without
  Django. Its public import paths are unchanged for scrud-django. What applies
  here: role IRIs come from builders its app registers when ready (DRF's, then
  ninja's, each only if installed and importable), so either front end gets
  role IRIs without importing scoped-rbac's front-end modules first; a
  malformed `OPERATORS`, `CEL_FUNCTIONS` or `CONDITIONAL_LIST_MAX_ROWS` raises
  `scoped_rbac.config.ConfigurationError`, still an `ImproperlyConfigured`; and
  `register_operator` and `register_cel_function` take effect even after the
  settings were first read.

## 0.20.1

Requires django-scoped-rbac 0.13.2 (#69).

### Changed

* **django-scoped-rbac 0.13.2 or later** (#69), for scoped-rbac's fixes: an
  `async def` ninja operation's 401 or 403 computes its `reasons` in the
  check, not on the event loop, so a model whose `to_cel()` queries no longer
  turns a refusal into a 500; an unimportable `SCOPED_RBAC["REQUEST_FIELDS"]`
  path is treated as a failing hook (logged at ERROR, and every condition that
  reads a variable is undetermined); and a copied `RequestPolicy` stays bound
  to its request.

## 0.20.0

Grant conditions can read the requester and the operation's facts, and a
refusal says why (#60). Which workflow moves a user may make on a resource
now, yes, no or depends, and the `my-work/mine/` list of the work a requester
may move along (#61). Requires django-scoped-rbac 0.13.1.

### Added

* **Facts in grant conditions.** `requester`, `action`, `stored`, `proposed`,
  `prior_states` and `transition`, supplied through scoped-rbac's
  `SCOPED_RBAC["REQUEST_FIELDS"]` hook `scrud_django.core.facts.request_fields`,
  and the CEL function `changed(stored, proposed, keys)`. scrud installs the
  hook as scoped-rbac's default when the app is ready, so every install has
  the facts without setting anything. A `when` always reads scrud's facts,
  over whatever the configured hook answers.
* **`scrud_django.E020`**, an Error: `SCOPED_RBAC["REQUEST_FIELDS"]` set to a
  hook that is not scrud's and does not declare `extends = True` (a hook
  extending scrud's calls it and sets that attribute). Conditions would read
  none of the facts, and a body field named like one in its place.
* **`when` on the `scrud_workflow` operator**: a CEL expression a listed
  transition must satisfy.
* **`reasons` on refusals**: 401 and 403 problems, and workflow 400s, carry
  the messages of the conditions that refused, to a requester who may read
  the item; the UI lists them.
* **`scrud_django.W013`** warns of a code-registered type with a top-level
  property named like a fact.

* **`scrud_django.core.moves`** (#61): `may_act`, `may_act_on` and
  `actionable` answer which workflow moves a user may make on a resource now,
  yes, no or depends, as the whole PUT making the move would be decided
  (the stored row's object check and the workflow check in every context),
  for any user and without an HTTP request. See the README, "What a user may
  do now, and my work".
* **`my-work`** (#61): a computed type of every API serving type families (ninja
  and DRF), `my-work/mine/[?family=<prefix IRI>]`, lists the instances the
  requester may read and may move along on their own grants, newest first, with
  their states and the yes or depends exits. `SCRUD_MY_WORK_MAX_ROWS` caps the
  rows examined; `complete` is false when it is reached.

### Changed

* **A content field named like a fact is shadowed**: `requester`, `action`,
  `stored`, `proposed`, `prior_states` and `transition` now read the fact in a
  grant condition, never the field. A `TypeDefinition` whose schema declares
  one is refused (400, `type-definition-invalid`).
* **An item route's request check defers what it cannot decide, which
  widens existing grants.** On scrud's item GET, HEAD, PUT, PATCH and DELETE
  routes (resource, family and UI item routes, and an app's own models'
  routes wrapped in `ModelWorkflow.covered` and writes through
  `ModelWorkflow.write` and `.delete`), every condition the request check
  cannot decide passes it and is decided by the object check (then a
  write's workflow and post-save checks; on an own model's covered route,
  scoped-rbac's request check asked again on the row, reading its
  `to_cel()` fields): one
  reading `stored` or `prior_states`, and one reading a content field the
  request lacks. So a conditional-only `http.GET`, `http.HEAD` or
  `http.DELETE` grant on a type's content fields, inert on its detail route
  until now (the body-less request check refused it), takes effect there on
  upgrade, decided on the stored content; so does a `http.PUT` grant on a
  field the body leaves out. Review such grants before upgrading. A
  requester whose grant is conditional on `stored` alone gets a 404 or the
  item where the request check answered 403. A DRF view override that
  skips `get_object()` under such a grant now raises `ImproperlyConfigured`
  (its write rolls back). Inheriting
  the default permissions gets `ItemRequestDefers`; explicit
  `permission_classes` keep `IsAuthorized`. `core.resources.check_request`
  stays strict. An own model's conditional-only grant on a field its
  `to_cel()` gives (`title != "t"` on a `http.DELETE`) takes effect the
  same way, where its request check refused it.
* **A check of an own model's row reads it as `stored`**: a governed row as
  its workflow state (`state_of`), any other as its `to_cel()`, else `{}`,
  never `null`, so `stored == null` is false for a stored row. This closes
  `stored == null || ...` on an own model's DELETE (and GET) and, through
  `ModelWorkflow` and DRF's `GenericViewMixin` object check, on its PUT,
  where every holder of such a grant could act on any row. scoped-rbac's
  blocks used without `ModelWorkflow.covered` still read null facts in a
  PUT's or PATCH's checks: never use that form there.
* **DRF's `GenericViewMixin` PUT and PATCH read the body as `proposed`**,
  in the request check (`stored` null there) and the object check (the
  row as `stored`), as ninja's covered routes do: `proposed == null` no
  longer passes such a write, and `proposed.text == "ok"` allows a write of
  `"ok"` only. Only the write's own checks (its action, on its type, of its
  row) read its facts: a check an app's permission class makes of another
  type during it reads them as null. `ModelWorkflow.covered` raises
  `ImproperlyConfigured` on an item route without its `lookup` path
  parameter, or whose hook loads another row than that lookup's.
* **The problem body gains a `reasons` member** on the refusals above.
* **Every API serving type families owns the slug `my-work`** (#61): every
  ninja `api()` that serves families, and `scrud_django.drf.urls`, routes the
  computed `my-work` type, so a stored family type whose slug is `my-work`
  is no longer reachable on the family router. Check for one before
  upgrading.

## 0.19.0

This release adds API versioning to the ninja front end: several versions
of one scrud API served side by side by one process, each mounted where the
app chooses, with its links, documents, OpenAPI document and deprecation
headers its own, while a resource served by several versions stays one
resource under one set of rules. A hand-written ninja API (a legacy `/v0`,
say) writes governed models through the same workflow check. It also adds
type families (types defined at runtime through the API, served on ninja
and DRF) and changes what the UI's list page and the core's list functions
answer a requester of a type whose methods leave out GET or who may only
create it. An unversioned `api()` answers as before. Some changes are
breaking: read Breaking changes before you upgrade, and run `migrate` (the
outbox app has a new migration).

### Breaking changes

* **Every ninja `api()` and `scrud_django.drf.urls` serve type families
  (#59), which costs queries and claims two slugs.** Upgrading changes
  these for an app that does nothing new. On ninja, `api(families=False)`
  turns them all off (and `api(based_on=...)` carries the choice): that
  API serves, lists and looks up no family type, so its services catalog
  lists none and reads no family, and its collection documents
  (`collections-json-schema/<slug>/`, `collections-json-ld/<slug>/`)
  answer 404 for a family type, as every API's do for a family type it
  does not serve; the UI bound to such an API serves no family type's
  pages. Those are decided per request (or per API the UI binds to); a
  lookup made without a request, by version label alone (`slug_for`,
  `type_options_for_slug`), cannot tell two unversioned APIs apart, so one
  with families beside one without can still find a family type there. The flag is ninja's: `scrud_django.drf.urls` has none, so a DRF
  app opts out by composing its own URL list in place of including it
  (below).
  * every `api()` owns the slugs `type-families` and `type-definitions` (the
    built-in `TypeFamily` and `TypeDefinition` types): an app type of
    `api(types=...)` with either slug makes `api()` raise
    `ImproperlyConfigured`;
  * every path under an API's prefix that none of its fixed routes matches
    costs database queries: the family router, mounted last, reads whether a
    type defined under a family has the slug before the path falls through
    to what the URLconf mounts after the API (or to Django's 404);
  * lookups that read no database before may read it now: `slug_for` and
    `type_options` of a type a version did not register (they fall back to
    the type a family serves there; `slug_for` and `type_options_for_slug`
    only when an API serving that version mounts a family router, while
    `type_options` reads the stored families whatever is mounted), and `ui_reverse` (and the UI's pages and embeds) for
    a slug no route names, when the API the UI binds to mounts one;
  * family types are served only through Django's sync (WSGI) handler: under
    ASGI the family lookups run on the event loop, where they cannot read
    the database, so they answer as without families (a family type's path
    is a 404 there) and log a warning once per process on the
    `scrud_django.urls` logger (follow-up `family-asgi`).
  * on DRF, `scrud_django.drf.urls` now ends with the family routes: any
    path under its include (or mounted after it) that no fixed route matches
    costs a family lookup (a savepoint plus queries) before it falls
    through; a DRF code type's slug is now a fixed slug, so a definition
    cannot take it; and the route names `family-list` and `family-detail` are
    now taken in the un-namespaced URL space. An app that wants none
    composes its own URL list from what `scrud_django.drf.urls` holds, less
    the families: the services catalog (`get_service_list`, `services`),
    the collection documents (`ResourceCollectionSchemaView`,
    `ResourceCollectionContextView`), `scoped_rbac.urls` and
    `scoped_rbac.semantic_urls`, the built-in types
    (`registration.built_in_resource_type_urls()`), the UI's types and the
    studio's computed types when those apps are installed
    (`ui_resource_type_urls()`, `studio_computed_type_urls()`), then a call
    of `registration.register_role_services()`, leaving out
    `family_resource_type_urls()` and `family_urls()`.
* **The UI's list page of every type, code types included, answers a
  requester who may create but not list with a page of no rows (#59).** It
  changes what three requesters get, for released types too:
  * a requester who may create the type but not list it (POST in the list's
    `Allow` for them) got 403 and now gets 200 with no rows, count, pager,
    `ETag` or `Last-Modified`, so a type can work as an intake form;
  * an anonymous visitor of a type that anonymous may create got 401 and now
    gets 200 with no rows (an app that redirects a 401 to its sign-in page
    no longer does for such types);
  * a requester who may list but not create, on a type whose methods leave
    out GET, got the rows the API refuses and now gets 405 (it is 200 with
    no rows when they may create).
  A stored `scrud:collection` wrapper's context gains `listed` (false on
  that page) and its `count` is `None` there. Embeds of a list withhold the
  rows the same way.
* **The core's list functions refuse a GET or HEAD of a type whose methods
  leave out GET, and its 405s carry `Allow` (#59).**
  `core.lists.readable_queryset`, `listed_rows` and `list_queryset`, and
  `core.resources.readable_queryset`, of a GET or HEAD now raise
  `MethodNotAllowedError` (405, with the list's `Allow`) for any type, code
  types included, whose `TypeOptions.methods` leave out GET, after the
  request check (a requester without the grant still gets `AccessDenied`
  first). A POST's list validators are not refused. `MethodNotAllowedError`
  takes `allow` (`MethodNotAllowedError(method, allow=...)`), which
  `load_for_read`, `destroy` and `validate_write` send, so the core's 405s
  now carry `Allow` (the UI's page 405s name the methods the page answers).
* **`core.writes.refuse_unserved` (and `core.resources.refuse_unserved`)
  takes a required keyword `item`.** v0.18.0's
  `refuse_unserved(resource_type, method)` is now
  `refuse_unserved(resource_type, method, *, item)` (`item`: the method was
  sent to the type's detail route, else its list), so that the 405's
  `Allow` lists that route's methods.
* **`ModelWorkflow.save_checked` raises `CheckedBodyMismatch` where it
  logged a warning.** When an own model's checked save wrote something other
  than it checked (a field of `values` holds another value in the saved
  row, compared as the field stores both, by `==` of the values the field
  prepares, so a JSON field's `1`, `1.0` and `true` are one value,
  follow-up `checked-write-json-equality`; or the saved row takes other
  transitions than the authorized ones: a `save` callable or a
  `Model.save` override changing what the policies read), it raises
  `scrud_django.exceptions.CheckedBodyMismatch` (500, code
  `checked_body_mismatch`), rolls the write back and sends nothing; the
  client gets its generic `default_detail` (see Changed for its
  `diagnosis`). Before, it sent the recomputed decision (`checked` false)
  and logged a WARNING.
  What a checked save guarantees is that the checked values are saved,
  field by field as the field stores them, and that the transitions are the
  authorized ones. See the README's "Your own models with workflow (ninja)".
* **`ModelWorkflow.save_checked` reads the workflow state from the stored
  row, not from the route's instance.** The prior state and contexts, the
  proposed ones (a copy of the stored row with `values` set) and the
  404-or-400 choice of a refusal are read from the row as read again under
  the lock. Before, they were read from the route's `instance` once the
  stored columns had been copied onto it, so a cached related object, a
  plain attribute (an `rbac_contexts` the route set, which scoped-rbac's
  `object_contexts` reads before the column) or a queryset annotation could
  decide the transition: a move out of a context whose policy refuses it
  could be checked under another context's policy (see Fixed). The rule
  is that `state_of` and `contexts_for` see stored fields and relations
  only. So a `state_of` (or a `schema_out`) that reads an annotation of the
  route's `queryset` changes: an annotation field it requires fails the
  write (a `ValidationError`, a 500); an optional one reads its default for
  the prior and proposed states, while the saved state that the
  checked-body check reads back through `queryset` may carry the
  annotation, so the write may be refused with `CheckedBodyMismatch`.
  Compute such a value from stored fields or relations instead.
  `instance` also loses its cached related objects and prefetches before
  `save`, so an edit made to a cached related object is not saved through
  it.
* **A governed model's `contexts_for` must give `str` contexts.** A
  `contexts_for` (the model's own, or scoped-rbac's `object_contexts` by
  default) giving anything but a `str` (one context) or an iterable of `str`
  (`None` items allowed, as `object_contexts` gives a nullable
  `rbac_context`), such as `[ctx, 5]`, whose non-`str` items the workflow
  check read as contexts no policy names, is a `TypeError` naming the model:
  on `ModelWorkflow`'s checked saves, and on a save outside the check (a
  plain `.save()`, the admin, a script), which used to save and log, as it
  fails one whose `contexts_for` raises. What is new: a list holding a
  non-`str` item (logged before, now raised), bytes (split into ints before)
  and a bare `str` (split into characters before, now one context); a bare
  `None`, an int or a model instance already raised in 0.18.0.
* **A create through `ModelWorkflow.save_checked` is rechecked where the row
  lands.** Own-model creates that succeeded in 0.18.0 return 403 until a
  grant exists in the context the row lands in; for a model with no
  `rbac_context`/`rbac_contexts`, a `contexts_for` giving `[]` lets only a
  superuser create. See the Fixed (Security) entry on the create recheck.
* **A checked create never updates a stored row.** A
  `ModelWorkflow.write` or `.save_checked` create (`instance` `None`)
  whose `values` names a key the database assigns (an `AutoField`,
  `BigAutoField` or `SmallAutoField` primary key, or an ancestor's key or
  parent link, when the root's primary key is one), stored or free, the
  natural key of a stored row (or, for a multi-table child, of a stored
  ancestor row), or a key value its field cannot take (infinity, an
  integer outside the write database's column range, or `None` for a
  natural key or a primary key with only a `db_default`, included;
  `None` for a key the save fills, an `AutoField`-family one or one with
  a `default`, names no key; `pk` naming also
  each parent's key Django's `Model.pk` setter sets: for a child with a
  primary key of its own, or a second parent), now gets
  `RequestFieldsInvalidError` (400) from `save_checked` (and the new
  `write`), where 0.18.0's `save_checked` updated the row, inserted it or
  answered 500. A `write` or `save_checked` create whose `save` inserts
  through `bulk_create` or raw SQL (no `post_save`; at the natural key
  `values` names too, unless the save then saves that row again, which
  cannot be told from a concurrent write's race and is the client's 400),
  returns a row it did
  not insert (an existing one from `get_or_create`, say), or inserts an
  instance of another model than the workflow's own concrete model (a
  subclass's included: an `Entry` workflow whose `save` creates a
  `Story`) now gets `CheckedBodyMismatch` (500), rolled back: a create's
  `save` must insert an instance of the workflow's own concrete model.
  See the Fixed (Security) entry.
* **A checked update naming a key with another value is refused before
  the save.** A `ModelWorkflow.write` or `.save_checked` update
  (`instance` given) whose `values` names a key of the row (`pk`, the
  primary key's name or `attname`, or for a multi-table child an
  ancestor's primary key or a parent link, by name or `attname`) with
  another value than the stored row's (`None` included) now gets
  `RequestFieldsInvalidError` (400, its `errors` keyed by the name used,
  "A key cannot be changed."), and one naming a key value the field
  cannot take the same 400 as a create (`"Not a valid primary key."`; an
  own-primary-key child's update echoing `pk` gets that message or "A key
  cannot be changed.", depending on whether its value parses as the
  parent key's type),
  where 0.18.0's `save_checked` saved another parent's row (see Fixed
  (Security)), refused after the save with scoped-rbac's
  `PrimaryKeyChanged` (also a 400, for the model's own primary key: now
  the scrud 400 before the save), or failed with a 500. A key echoed
  back with its stored value is accepted, in any form the field takes
  (see Fixed). Naming `pk` sets each parent's
  key whose link is not the primary key too (Django's `Model.pk`
  setter), so `pk` must hold those as well: for a child with a primary
  key of its own an update naming `pk` is refused (it was a 500); name
  the child's key by its field's name. A key given `None` is such another
  value on an update ("A key cannot be changed."), while a create reads
  `None` for a key its save fills as no key: a route sharing one schema
  for create and update with `id: int | None = None` and sending
  `payload.model_dump()` as `values` gives `{"id": None}` on every update
  whose body leaves the key out, and is refused. Send
  `payload.model_dump(exclude_unset=True)` (pydantic v2; ninja's
  `payload.dict(exclude_unset=True)` is the same), or leave the key out
  of the update schema.
* **A checked create giving `None` for a key its save does not fill is
  refused.** A `write` or `save_checked` create whose `values` give
  `None` for a natural key, or for a primary key with only a
  `db_default`, now gets `RequestFieldsInvalidError` (400, "Not a valid
  primary key.", keyed by the name used) before any lookup or save,
  where 0.18.0's `save_checked` passed it unchecked to the route's
  `save` (a `Model(**values).save()` stored a `CharField` key as `""`,
  and an integer key depended on the backend). `None` for a key the save
  fills (an `AutoField`-family
  primary key, or one with a `default`, such as a UUID's `uuid4`) names
  no key: such a create inserts a row with a fresh key, as 0.18.0's did.
  The `db_default` case is follow-up `checked-create-db-filled-keys`.
* **`type-documents` is a reserved slug for every `api()`, unversioned
  included.** A version serves its generated documents at
  `type-documents/<slug>/`, and `scrud_django.ninja.api.RESERVED_SLUGS`
  now holds `type-documents` for every API: a `TypeSpec` with that slug is
  `ImproperlyConfigured` when any `api()` is built, where an unversioned
  API served it in 0.18.0.
* **A stored type has one representation in the process, and a type IRI
  is a stored type or a computed type, unversioned registrations
  included.** The first stored spec registered for a type
  IRI (by an unversioned `api()`, a version, `json_resource_type` or
  `TypeSpec.register()`) is kept for the process, and a later one whose
  representation differs (`registration.representation_differences`: its
  schema, context or indexing policy function, revision, `schema_uri`,
  `uses_reversion`, media type, ...; not `register_service`, which
  touches no column of the row; and its hooks,
  except between unversioned registrations alone, below) is
  `ImproperlyConfigured`, naming both registrations and what differs;
  `api()` refuses it before it registers anything, and an `api()` build
  that fails after registering its types withdraws their claims, so that
  a corrected build may register another schema or context (an earlier
  build's claims stand; the row writes the failed build left pending go
  with its claims, Fixed below; the hooks, written row and catalog entry
  it recorded stay, and a version's other hooks, or another slug's, are
  refused against them: follow-up `failed-build-leftovers`). In 0.18.0 two
  unversioned registrations of one IRI with different documents (two
  `api()`s, or `api()` beside `json_resource_type`) both built, and the one
  `ResourceType` row held whichever schema registered last: the other API
  checked writes against it (valid bodies got 400), and each process start
  rewrote the row. Likewise every json or computed spec, and DRF's
  `computed_resource_type` (with or without `viewset_class`), claims its
  IRI with its kind, and a registration of the other kind (a stored type
  and a computed type under one IRI) is `ImproperlyConfigured`, naming
  both registrations and both kinds, whoever registers them: two
  unversioned `api()`s, an unversioned API and a version, or two
  versions, in either order. 0.18.0 built two unversioned `api()`s
  serving one IRI as a stored type and as a computed type: the row took
  the computed type's schema (the stored type's valid bodies got 400) and
  stopped its revision history, and under one slug the stored type's
  hooks were replaced by the computed type's `compute`. Such apps are now
  refused at their URLconf's import (`scrud_django.E016` reports either
  between versions only should that check be bypassed). Two computed
  registrations of one IRI, by different API versions or unversioned,
  are still each one's own (follow-up `versioned-computed-row-churn`);
  one version's are compared (below).
  Functions are compared by value, as hooks are: the same function, or one
  built again alike (a URLconf imported again), is the same, and so is a
  `functools.partial` whose function is the same by these rules
  (`functools.partial(SCHEMA.copy)` built again) and whose arguments
  and keywords (read through the `partial` type, not a subclass's own
  properties) are the same type-strictly, and whose own instance state
  (a partial's attributes, and a subclass's slots, which its `__call__`
  may read) is the same too (compared type-strictly, as its arguments
  are: a partial whose state or arguments hold a function built again is
  another representation), a built-in method that is the
  same method of the same object (`SCHEMA.copy`), or a callable object of the
  same type that is equal by its own `__eq__` (one without an `__eq__`,
  built again, is another representation); two separately written
  functions returning the same document (two lambdas) are not, nor are a
  function and none, whatever the function's `__eq__` says, nor two
  arguments whose comparison raises an `Exception` (never one out of
  `api()`). A spec's kind and media type are compared type-strictly, and
  are plain `str`s (or `None`, for the media type), as are its slug and
  IRI: a `str` subclass, whose own `==` or `!=` would decide every
  comparison of them (and whose own `__hash__` would miss the
  registrations of its type IRI made before, so that no representation
  was compared), is `ImproperlyConfigured` when the spec is built, and so
  is one given as DRF's `computed_resource_type`'s IRI or slug. A
  function's module globals, and anything it reads when called (settings,
  say), are not compared: the same function executed again under other
  globals counts as the same. Hooks keep
  their own rule, which accepts neither a partial nor a callable object. So
  build every registration of a type from one spec, or from the same
  module-level functions, or give the other representation a type IRI of
  its own. Between unversioned registrations alone, hooks keep their
  0.18.0 rules (under the same slug a second registration replaces them,
  with a warning; under another slug they must be the same objects); once
  a version serves the type, they are fixed too.

### Added

* **Types defined through the API, served by family (#59).** The built-in
  types `TypeFamily` (`http://api.openteams.com/json-ld/TypeFamily`, slug
  `type-families`) and `TypeDefinition`
  (`http://api.openteams.com/json-ld/TypeDefinition`, slug
  `type-definitions`) create and revise resource types at runtime. A family
  is a prefix of type IRIs (an absolute IRI ending in `/` or `#`; no nesting
  or overlap; none covering an IRI code claims), optionally limited to API
  version labels, declared in code with `scrud_django.families.type_family(
  prefix, *, options=...)` or stored as a `TypeFamily`; a `TypeDefinition`
  (`type_uri`, `slug`, `schema`, `context`, `served`) stores the type's
  `ResourceType` row and documents, and every API (ninja or DRF) that serves its
  family serves it at once, through one fall-through family router per API
  (route names `family-list` and `family-detail`). `type_uri` and `slug` are
  fixed once created; `revision` is assigned by the server (1, and one more
  when the schema or context changes), the row is updated in place and the
  history is the definition's reversion history; `served` accepts only
  `"latest"` until S9 (#65). A schema change that rejects a stored resource,
  and deleting a definition or a family while types are in use, are refused.
  DRF serves them too, through `scrud_django.drf.families.family_urls()` (the
  last route of `scrud_django.drf.urls`), applying a code family's
  `TypeOptions` hooks as ninja does (`ResourceViewMixin.write_body` is the
  new step giving a create or update its body). A code family whose
  `TypeOptions.methods` leave out GET refuses its list's GET and HEAD 405
  (with the list's `Allow`) on both front ends, after the request check.
  The UI's list page of a requester who may create but not list changes
  too: see Breaking changes. `api(..., families=False)` leaves them out (`api(based_on=...)` carries
  the choice). New problem types: `type-definition-invalid`,
  `type-family-invalid` (400), `type-in-use` and `type-family-in-use` (409).
  The Warning `scrud_django.W012` reports a code-claimed IRI under a stored
  family. See the README's "Types defined through the API". New public
  helpers: `core.resources.route_allow(resource_type, *, item)` (the
  methods a route's `Allow` lists), `core.urls.type_reverse` (a type's
  route URL, within the serving API and version), `core.lists.shown_rows`
  (the rows a type's `list_rows` shows, `listed_rows`' step after
  `readable_queryset`) and `core.writes.prepared_copy` (the body as a
  type's `prepare_write` returns it), for a front end that lists or saves
  itself, as the DRF family routes do; `core.urls.mounts_family_router`
  (whether the API serving a request mounts a family router, false for
  `api(families=False)`) and `core.families.collection_type_for_slug` (the
  type a collection document of a slug describes in that API, `None` for a
  family type it does not serve).

* **Versioned APIs.** `scrud_django.ninja.api()` takes `label` (a version,
  identified by its label: a plain `str` (not a subclass) matching
  `^[a-z0-9][a-z0-9._-]*\Z` whole (no trailing newline), of at most
  64 characters; the namespace `scrud-<label>` unless `urls_namespace`
  names one; `version=` stays django-ninja's OpenAPI `info.version`),
  `routers` (own-model router factories, `callable(ctx) -> Router`, by
  prefix; an unversioned API also takes `ninja.Router` instances),
  `based_on` (an earlier API's declaration carried forward) with `add`,
  `add_routers`, `replace` and `remove`, and `deprecated`, `sunset`
  (timezone-aware `datetime`s; a `date` is `ImproperlyConfigured`),
  `deprecation_link` and `sunset_link` (`ImproperlyConfigured` for a
  link holding a character a URI does not hold unencoded (RFC 3986: a
  space, `"`, `<`, `>`, a control or non-ASCII character, a `%` not
  followed by two hex digits; percent-encode it; a query string and a
  fragment are kept), a date the headers cannot write (a `sunset` late on
  31 December 9999 west of UTC), a `urls_namespace` that is not a plain
  non-empty `str` or holds a `:`, whitespace, a control character (Unicode
  Cc), a line or paragraph separator, or a lone surrogate, and a namespace
  another label already uses). A stored type
  is served under a
  slug of its own in a version with `TypeSpec.with_slug(slug)`.
  `based_on` carries the base's types and router factories only, neither
  `ui_types` nor django-ninja's keywords (`docs_url`, `openapi_url`, ...).
  Links,
  HTTP Schema Resources and the service catalog stay in the version that
  serves the request, under any prefix and outer namespace. See the
  README's "Versioned APIs".
* **`ApiContext`.** `scrud_django.ninja.versions.ApiContext`, the context a
  router factory is called with: `label`, `urls_namespace` (which a
  version's context requires; `ImproperlyConfigured` for a label no
  version could have, or a version's namespace that is not a plain
  non-empty `str` without `:`, whitespace, a control character (Unicode
  Cc), a line or paragraph separator, or a lone surrogate),
  `full_namespace()`, `reverse(...)`, `register_documents(...)`,
  `schema_link(iri)` and `context_link(iri)`; `full_namespace()` and
  `reverse(...)` read the URLconf in use, as Django's `reverse` does (a
  request's own `request.urlconf` included). `ScrudNinjaAPI` describes a
  built API (`scrud_version`, `scrud_context`, `scrud_declaration`,
  `scrud_specs`, `scrud_routers`).
* **Links stay in their version.** A link a version emits (an `href`,
  `Location`, a `Link`, the catalog, an HTTP Schema Resource, a workflow
  policy's URL) is reversed within the version's full namespace only:
  when it does not reverse there, `scrud_django.core.urls.absolute_reverse`
  and `first_absolute_reverse` log at ERROR on `scrud_django.urls` and
  raise `NoReverseMatch`, never trying the bare name or another API's
  namespace. The last-resort fallbacks (a reverse with no request, or for
  a request no API serves, the UI's included) never pick a version's
  namespace: a version's route is found by naming the version (the UI's
  `SCRUD_UI["API_VERSION"]`), never by trial.
* **One stored type, one set of hooks; lookups per version.** A stored
  type registered both unversioned (an `api()` without `label`, or
  `TypeSpec.register()`) and by a version carries the same hooks
  (`TypeOptions`) in both, in either order: otherwise the later
  registration is `ImproperlyConfigured`, naming both, and nothing of it
  is recorded, as a write through the version would skip the unversioned
  registration's checks. Hooks are compared by value (the same code,
  closed-over values and defaults; a bound method's object the same or
  equal by an `__eq__` of its own), so a URLconf imported again is
  accepted; computed types are registered per version and are exempt.
  Beyond its hooks, a stored type's whole spec is one wherever it is
  served, two versions and a label declared again included (see
  Breaking changes: "A stored type has one representation in the
  process").
  Inside a version, a type's hooks (`core.types.type_options`), a slug's
  type (`type_options_for_slug`, `registration.get_resource_type_for`)
  and a type's slug (`slug_for`, `served_slug`, `route_name`) are looked
  up in the serving version, then in the unversioned registrations, never
  in another version's: a slug the version does not serve answers 404,
  an unversioned slug that the version uses for another type, or whose
  type it serves under another slug, is not used, and `served_slug` and
  `route_name` raise `LookupError` for a type the version does not serve.
  `type_options` falls back to the unversioned registration, gives a
  built-in type `TypeOptions()`, and raises `LookupError` only for another
  type IRI that neither the version nor any unversioned API registered
  (its routing answers 404 first), never answering with no hooks.
  A version's registration that hit a database error (the database
  unreachable when the URLconf was imported) is pending by the type's
  IRI, and the type's next read in the version registers it, a built-in
  type's read by its slug included.
  A label's declaration is fixed for the process: building it again with
  another served set (its types' IRIs by slug, its routers' prefixes) is
  `ImproperlyConfigured` before anything is registered, and built again
  alike (a second URLconf routing it) it is registered again in place,
  nothing of it forgotten meanwhile; building it again with another
  version (namespace, deprecation, OpenAPI `version`), or re-registering
  a type with another spec (hooks, schema or context function, ...; a
  computed type's `schema_func`, `context_func` and slug too, compared
  with the label's earlier spec by value before anything is registered,
  so the documents its first build registered stay served; as for a
  stored type, a computed `schema_func` that is a bound method of an
  object without an `__eq__` of its own, built again, is another) or a
  governed model with another state (its
  `contexts_for` and `state_of` compared by the same by-value rule as
  hooks; a workflow built with `schema_out=` has that class compared, by
  `==`), is `ImproperlyConfigured`, and a label's first build that fails
  declares
  nothing. Building a label within its own build (a router factory of
  the version calling `api()` with its label, directly or through another
  label's build) is `ImproperlyConfigured` before its served set is
  checked or anything is registered, so only the outermost build of a
  label ever resets it. A version cannot take the unversioned API's
  namespace, `scrud`.
* **Version-local documents.** A version serves the JSON Schema and JSON-LD
  context of its computed and own-model types as its own code generates
  them, at `type-documents/<slug>/json-schema/` and
  `type-documents/<slug>/json-ld/` under its mount, and their `Link`s name
  them (`scrud_django.core.documents`). A type the version serves through
  a type spec (stored, computed or built-in) has its spec's documents: an
  own-model router factory registering documents for it
  (`ApiContext.register_documents`) is `ImproperlyConfigured`, and so is
  a type spec of the version for a type whose documents a factory of it
  registered. A factory registers documents only for the API `api()` is
  building it for: through a context of another label (another version's,
  or unversioned in a version) it is `ImproperlyConfigured`.
* **Deprecation headers.** A deprecated version's responses carry
  `Deprecation` (RFC 9745), `Sunset` (RFC 8594) and `Link` relations
  `deprecation` and `sunset` (appended to the relations a response already
  links), but for those Django's own handlers answer (a 404 for a path that
  matches no route of the version, or for the version's root itself,
  django-ninja's `api-root`; a 500 outside `DEBUG`), and its OpenAPI
  document marks every operation `deprecated`. Its
  OpenAPI `info.version` is the label unless ninja's `version=` names
  another.
* **`SCRUD_UI["API_VERSION"]`.** The label of the version the UI app reads
  through and links into. Unset, the UI binds to the one scrud API the
  URLconf routes. Three setups bind it to no API: an `API_VERSION` that
  names no version the URLconf routes exactly once (a typo, or a version
  routed under several namespaces); a `SCRUD_UI` that is not a mapping (a
  falsy one, `[]`, `""`, `0` or `False`, included: only an unset or
  `None` `SCRUD_UI` is `{}`); and several scrud APIs, one of them a
  version, with no `API_VERSION`. Its pages and the studio then answer
  404, its embeds refuse and its branch prefixes find no API base: it
  never reads through another API than the one named.
  `scrud_django_ui.E003` reports each case (for a version routed under
  several namespaces, pointing at `scrud_django.E014`). One scrud API, or
  several unversioned ones only, need no setting and bind as before.
  The one unversioned API is bound at its full namespace too
  (`outer:scrud-ninja` under an outer `include`): the UI reverses its
  routes there, and its embeds resolve the paths `api_url` gives.
  The UI looks for a type's routes with `scrud_django.ui.conf.ui_route_name`
  and `ui_reverse`; `ui_api()` gives the binding
  (`scrud_django.ui.conf.UNBOUND` for none) that `ui_namespace()` and
  `ui_version()` both read. See `docs/ui.md`, "Enabling the app".
* **`ModelWorkflow.write` and `ModelWorkflow.delete`.** A hand-written ninja
  route (a plain `NinjaAPI`'s) writes and deletes a governed model with
  every check a scrud own-model route applies, authorized as a POST to the
  list, a PUT to the item or a DELETE whatever the route's method, raising
  the same errors untranslated. An update's or delete's object check reads
  the row as stored, read again and locked in the write's transaction, never
  the instance the route passes, which it may have changed or read before
  another write moved the row. A row in a reserved context, by its
  `rbac_context` column or by any context its `contexts_for` gives (one a
  relation gives included), is `ObjectNotFound` to every user, a superuser
  included, and is neither saved nor deleted; the README's own-model
  router's `stored_check` refuses it the same way. A call refused before
  the save or delete (a 404 for a row the user may not read included)
  leaves that instance as
  passed; one refused after it (scoped-rbac's post-save check,
  `CheckedBodyMismatch`) is rolled back in the database but not on the
  instance. They evaluate no
  conditional request (no `If-Match`, 412 or 428): a route comparing an
  ETag itself before the call narrows the lost-update window but does not close it, as the
  comparison runs outside the row's lock (follow-up
  `model-workflow-write-if-match`). `workflow_check` takes `label`.
  `scrud_django.core.transitions.governing(model, iri, *, versioned=False)`
  gives the registration that governs a model's workflow state.
* **`check_stored=` on `ModelWorkflow.save_checked` and `delete_checked`.**
  An own-model route passes its object check (what `rbac_load` checked of
  the row as it loaded it) as `check_stored=`, a callable taking the stored
  row and raising to refuse; it is run on the row as read again and locked,
  in the write's transaction, before an update's workflow check or the
  delete, so a row another request moved after the route's load is checked
  where it now is. The README's own-model router passes it (follow-up
  `own-model-load-to-lock-race`). Passed to a create (`instance` `None`,
  no stored row), it is a `TypeError`, never skipped.
* **`api_label`.** `WorkflowDecision.api_label`, and the keyword argument
  `api_label` of `scrud_post_save` and `scrud_post_delete`: the label of the
  API version that carried the write (`None` for an unversioned API or
  server code; a hand-written route's own with `write(..., api_label=...)`),
  for audit only. A route's label is recorded apart from the serving label
  (`scrud_django.core.versions.audit_as`, `audit_label`): it never switches
  the lookups (slugs, hooks, the catalog) to the version it names. The
  workflow actions a write schedules run, on commit, serving its version
  and recording its label, even under `ATOMIC_REQUESTS`, so the saves they
  make record it. `write` and `delete` refuse an `api_label` that is not a
  plain `str` (not a subclass) of 1 to 64 characters (the outbox column's
  width) without a control character (Unicode Cc, a trailing newline
  included), a line or paragraph separator, or a lone surrogate with a
  `ValueError`, before any check, and so do `audit_as` and a
  `WorkflowDecision` built with one; such a label need not look like a
  version's. `serving_as` refuses a label no version could have (a plain
  `str` matching the version label pattern whole, of at most 64
  characters).
* **`label=` on the registration helpers.** `TypeSpec.register(label=...)`,
  `scrud_django.services.add_service(..., label=...)` and
  `scrud_django.registration.register_role_services(label=...)` register a
  type, a service catalog entry or the role routes' catalog entries for
  one API version (`api(label=...)` calls them so; with no `label`, as
  before, unversioned), as do `workflow_check(..., label=...)` and
  `core.transitions.govern(..., label=...)` for a governed model, and
  `core.types.register_type_options(..., label=...)` for a type's hooks;
  `ApiContext.label` is the label a router factory builds for. `label`
  names a version everywhere; `version=` is only django-ninja's. Each
  helper refuses a `label` no version could have (`"v1\n"`, say, which
  would register under a key no version serves) with a `ValueError`, as
  `serving_as` does, before it registers anything.
* **`OutboxEvent.api_label`.** The outbox records the label too. The
  migration `scrud_django_outbox.0002_outboxevent_api_label` adds the
  column: run `migrate`.
* **System checks `scrud_django.E014` to `E019` and
  `scrud_django_ui.E003`.** `E014`: a version routed under several
  namespaces, or declared by the URLconf and not routed. `E015`: within a
  version, a slug served twice or a type IRI under two slugs. `E016`: a
  stored type served by versions with different specs, or as a computed
  type by another version under its IRI (both of which their registration
  already refuses). `E017`: an own
  model governed by versions with different states (`state_of`,
  `schema_out` or `contexts_for`). `E018`: a type whose versions place
  `rbac_context` differently in the schemas they generate for it (an
  own-model router's input schema, else its schema, and a computed
  type's schema); a schema it cannot read (a class, a local `$ref`
  pointing at nothing, a malformed shape) is an `E018` naming the type and
  the version, never a crash of `manage.py check`; a `$ref` into a list
  (`#/allOf/0`, `#/prefixItems/1`), a self-referencing model's root
  `$ref` and a percent-encoded pointer are followed, and an Enum's type is
  its JSON type. The check calls document callables: one that raises a
  database error (a table `migrate` has not created yet; an
  `InterfaceError`, a closed or unusable connection, included) is the
  Warning `scrud_django.W011`, so `migrate` still runs (when the default
  database's connection is inside an atomic block the call runs under a
  savepoint there, so a failed query does not abort an enclosing
  PostgreSQL transaction); any other exception from the call is an `E018`.
  It walks `properties` only (not `items` or `additionalProperties`), and
  reads the schema `false` as admitting nothing.
  `E019`: a routed version whose types' routes do not reverse within its
  namespace as scrud reverses its links (a prefix that captures a path
  parameter, say). `E015` reports, in practice, what involves an
  own-model router's prefix: `api()` already refuses its own types sharing
  a slug or an IRI. `scrud_django_ui.E003`: the UI cannot bind to one API
  (several, one a version, and no `API_VERSION`; an `API_VERSION` naming no
  version routed once; a `SCRUD_UI` that is not a mapping; a bound version
  not serving the UI's types); for a version routed under several
  namespaces it points at `E014`. `E010` also
  reports a version's namespace included twice in one full namespace.

### Changed

* **Every ninja `api()` and `scrud_django.drf.urls` serve two more built-in
  types, and the services catalog lists family types.** They serve
  `TypeFamily` and `TypeDefinition` (so `type-families` and
  `type-definitions` are reserved slugs and appear in the services catalog
  and the studio's type browser; ninja's `api(families=False)` leaves them
  out, DRF's `scrud_django.drf.urls` has no such flag), and the services
  catalog (shared by ninja and DRF, whose `scrud_django.drf.urls` mounts
  `family_urls()`) lists, per request, the stored types the requesting API
  serves through its families. A `ResourceType` row for a family type has no
  code registration: tools that listed only registered types now see these
  too.

* **`govern` refuses a non-model.** `core.transitions.govern` refuses a
  `model` that is not a Django model class with a `TypeError`, before it
  records anything. In 0.18.0 a non-model raised `AttributeError`
  part-way, and a saved model instance was recorded, governing nothing.
* **`CheckedBodyMismatch` keeps its diagnosis apart.** Its `detail`, its
  `str()`, its `args` (so its `repr()`) and DRF's view of it (`as_drf`,
  DRF's own exception handler) are its generic `default_detail`, which
  scrud's error handlers answer as the problem's `detail` on either front
  end and in the UI's notices. The
  diagnosis, naming the model, the primary key, the type IRI and the
  differing fields, is on `CheckedBodyMismatch.diagnosis` (the
  constructor's first argument) and is logged once at ERROR on the
  `scrud_django.errors` logger where it is raised ("Refused a checked
  save: ..."), whether a handler answers it or it escapes as a 500. A
  route answering it in its own shape answers `default_detail` and logs
  nothing more.
* **Two unversioned registrations of a type with bound hooks of different
  objects log the replacement.** Hooks are compared as the version rule
  compares them: a bound method's object must be the same, or equal by an
  `__eq__` of its own, and a `staticmethod` or `classmethod` is compared
  by its function. The WARNING a same-slug replacement with different
  hooks logs now also fires when only a bound hook's object differs; what
  is registered is unchanged.
* **Hooks are compared type-strictly.** The values a hook closes over and
  defaults to are compared type-strictly where 0.18.0 compared them with
  `==` (and so is a bound hook's object, which 0.18.0 did not compare,
  above): `1` is not `True`, `0` is not `0.0`, `-0.0` is not `0.0`, a
  `frozenset` is not a `set`, directly and at any depth of a tuple, list,
  set, dict, `defaultdict` (and its factory, compared as a hook is: a lambda
  or `functools.partial` built again is the same, another lambda is not),
  `deque` (and its `maxlen`), `ChainMap` (its maps, and whatever is set on
  it: a `__missing__` its `[]` calls), `range`, `slice`,
  `types.SimpleNamespace` (its attributes) or dataclass instance (every
  field, `compare=False` ones too, its instance state, `vars()` and
  `__slots__` values, so an attribute set from an `InitVar` counts, and the
  instance equal by its own `==`: one with `eq=False` built again is not the
  same; over a built-in base, what that base holds too: a
  `functools.partial`'s function, arguments and keywords, and a
  `bytearray`'s, `array.array`'s, `datetime.date`'s or `timedelta`'s
  value, compared by that base's own `==` and its getset attributes, such
  as an `array`'s `typecode` and a `datetime`'s `tzinfo` and `fold`).
  A dataclass over a `functools.partial` whose function is a lambda or
  closure built again is therefore not the same, as a plain `partial` is
  not. Instance state counts whatever it holds: a
  `functools.cached_property` populated on one instance and not on the other
  (or populated with values not the same), or a function built in
  `__post_init__`, makes a value built again not the same, and a version
  whose hook closes over one cannot be built twice (fail closed); instance
  state is read through the descriptors the classes of the value's MRO
  define for themselves, not through a `__getattribute__` of its own, and
  state a class hides from those reads is not the same either: behind a
  `__dict__` property or another descriptor stored as `__dict__`, in a
  slot whose descriptor is gone or renamed (one whose name is dropped from
  a reassigned `__slots__` too is found by the size of the instance's
  layout), in a built-in base without an `==` of its own (an exception's,
  an `io.FileIO`'s),
  or behind a `__buffer__` of a `bytearray` subclass's own, which that
  base's `==` reads. State held elsewhere (outside the object, in a
  function's `__globals__`) or hidden by a metaclass is not compared
  (follow-up `same-value-equality-fallback`). A set's elements and a
  dict's keys are compared from both sides, so a loose `==` (a
  `Counter`'s, which ignores zero counts) does not hide one; a plain
  dict's order is not compared, an `OrderedDict`'s is. A
  mapping proxy is compared by the mapping it wraps when that is a `dict`,
  `OrderedDict`, `defaultdict` or `ChainMap` exactly, the same class in
  both; a proxy over any other mapping (a `UserDict`, a dict subclass, a
  `Mapping` of the app's own) is not the same, even built again alike (fail
  closed: such a mapping may answer a missing key, or copy itself, in ways
  its items do not show), so a version whose hook closes over one cannot be
  built twice. The wrapped mapping is found through CPython's garbage
  collector: on another Python implementation no proxy is the same. A
  `float` is compared by its IEEE 754 bytes (a NaN's sign counts, as
  `-0.0`'s does) and a `complex` by its two parts so; a `Decimal` by sign,
  digits and exponent (`Decimal("-0")` is not `Decimal("0")`). A subclass of
  one of those types (a `namedtuple`, a `Counter`, a `float` or `int`
  subclass) is also compared by its instance state, and what it holds is
  read through its base type; it is compared by its own `==` too when a
  class of its MRO before that type defines `__eq__` (a `Counter`), when
  that type is `deque` or `ChainMap` (whose `==` reads it through methods
  a subclass may override, which may read state held outside it), or when
  a class of its MRO defines its own `__getattribute__`, `__getattr__` or
  `__class__` (the generic ones of `object` and of the types listed here
  aside), and not otherwise (a `namedtuple`, a `list` subclass), the base
  type's `==` reading nothing the type-strict comparison does not. A value
  is classified by its own type, not by the `__class__` it answers: a
  Django lazy object (a `LazyObject`, such as `SimpleLazyObject`, whose
  `==` is its wrapped value's) is the same as another of its class when
  the values they wrap are the same, each read from the object's own
  instance dict, not through it, and set up first through its class's
  `_setup` if it is not yet, when its instance state (its instance dict
  but the wrapped value and its setup function, and its slots) is the
  same, and when it is equal by its own `==` if a subclass defines one;
  one whose setup raises is not the same. Its setup function is not
  compared (built again, it is another function): the wrapped value
  decides. One whose class redefines how it reads what it wraps (a class
  of its MRO other than Django's `LazyObject` and `SimpleLazyObject`
  defines `_wrapped`, `_setupfunc`, `__getattribute__` or `__getattr__`,
  through which its proxy may read another value than the one compared,
  such as its setup function's result called afresh) is the same as no
  other object, even built again alike (fail closed): a version whose hook
  closes over one cannot be built twice. A
  comparison that raises an `Exception`, or would never end (two distinct
  values each referring to itself, stopped by Python's recursion limit),
  is not the same. Within one comparison a pair of values found the same is
  not compared again, so nested and shared values (a dataclass, whose
  instance state holds its fields again; a tuple holding one value twice at
  every level) cost one comparison per distinct pair, besides the cost of a
  value's own `==` where it is called (follow-up `same-value-own-eq-cost`).
  A value of a class defined again (an `IntEnum` member or a `namedtuple`
  whose class a URLconf module executed again defines) is not the same,
  since its class is new. A NaN built again (a distinct `float("nan")` of
  the same sign), directly or inside a plain tuple, list, `deque`, `slice`,
  as a dict's value or inside a subclass compared without its `==` (a
  `namedtuple`), and a `float` subclass's NaN built again, are now the
  same, where `==` said they differed. In 0.18.0 this comparison only
  decided whether an unversioned registration replacing a type's hooks
  under the same slug logged its WARNING: that WARNING now also fires for
  values only `==` called equal (and no longer for such a NaN); what is
  registered is unchanged. Where this release requires hooks to be the same, the
  comparison is type-strict and a difference is refused: a version's hooks
  for a stored type against its unversioned registration's, a version
  registering a type again, the one-representation check wherever a version
  registers the type (Breaking changes: "A stored type has one
  representation in the process", whose document functions, `schema_func`
  and the like, are compared this way between unversioned registrations too)
  and a version governing a model again (its `contexts_for`, and its
  `state_of` when it was built with one rather than a `schema_out` class).
  Two unversioned registrations under different slugs still need the very
  same hook objects, as in 0.18.0. Comparing two sets of hooks raises no
  `Exception` (a `KeyboardInterrupt` or `SystemExit` from an `__eq__` still
  propagates): an option compared with `==` whose comparison raises one (a
  `content_filter` that is no bool, with such an `__eq__`), or a hook whose
  code cannot be read, makes them other hooks, so an unversioned
  registration under the same slug replaces them with the WARNING and a
  version refuses them (0.18.0 raised such a `content_filter`'s error out of
  the unversioned registration). Code is compared only for a plain function
  (itself, or wrapped in a bound method, `staticmethod` or `classmethod`):
  any other hook, a callable object answering a `__code__` of its own
  included, is one only with itself; a `defaultdict` factory that is a
  `functools.partial` is read through the `partial` type, not a subclass's
  own properties, and its own instance state counts, as a stored type's
  `functools.partial` argument's does (above).
* **`api(urls_namespace=None)` passed explicitly means `scrud`.** It was
  ninja's own default namespace (`api-1.0.0`); the parameter now defaults to
  `None`, which is `scrud` (a version's `scrud-<label>`).
* **A workflow policy's URL in an error body goes through
  `absolute_reverse`.** `StoredPolicyReference.url` keeps DRF's `?format=`
  and versioning on the DRF routes, stays in the version that serves the
  request, and falls back to a noted ninja namespace where it used to be
  `None`.
* **`api()` returns a `ScrudNinjaAPI`**, a `NinjaAPI` subclass, for an
  unversioned API too.
* **The bare-name fallback of `absolute_reverse` is logged at DEBUG** on the
  `scrud_django.urls` logger, outside versions (the order is unchanged).
* **A write `ModelWorkflow.save_checked` refuses before `save` leaves the
  route's `instance` as passed.** The stored column values are copied onto it (and
  its cached related objects dropped) once the workflow check has passed,
  just before `save`; before, they were copied as soon as the row was
  locked, so a refused write left `instance` holding the stored row's
  columns. A write refused after `save` (scoped-rbac's post-save check,
  `CheckedBodyMismatch`) is rolled back in the database, not on
  `instance`.

### Fixed

* **Security: a create through `ModelWorkflow.save_checked` (and the
  new `write`) is authorized where the row lands.** For a model whose contexts come from
  a relation (`contexts_for` reads a parent), scoped-rbac's post-save check
  skips a created object with no `rbac_context` or `rbac_contexts` of its
  own, so a create was authorized only in the contexts the body named. The
  request's method is now required on the saved object in
  `contexts_for(obj)` (`AccessDenied` otherwise, rolled back): a create
  that 0.18.0 accepted for want of that check is refused. It is listed
  here as a fix, and also under Breaking, as creates 0.18.0 accepted may now
  be refused. Follow-up `scoped-rbac-create-recheck-skips-contexts-for`.
* **Security: a checked create never updates a stored row.** A create
  through `ModelWorkflow.write` or `.save_checked` (`instance` `None`)
  whose `values` named the primary key of a stored row, saved as routes
  save a create (`Model(**values).save()`), updated that row: Django's
  `save()` updates the row of a stored key. The update skipped the PUT
  object check, the readability check and the transition from the row's
  stored state, and `scrud_post_save` reported a CREATE, so a user who
  may create in one context could overwrite a row in another and move it
  into theirs. A key the database assigns (an `AutoField`-family primary
  key, or a multi-table root ancestor's) is now refused, stored or free,
  before any lookup (`RequestFieldsInvalidError`, 400, keyed by the name
  `values` gave the key): a free one would also take an id a PostgreSQL
  sequence gives later, failing a later create. A natural key (one the
  client chooses, a `default` included) of a stored row is refused with
  the same 400 before `save` (looked up, without a lock), and after
  `save` the returned object must be a row the save inserted (Django's
  `post_save` with `created`), else the write is rolled back: the same 400 when
  `values` names its key and the save updated that row (stored
  concurrently after the lookup), else `CheckedBodyMismatch` (500, logged:
  the route's save updated a stored row, inserted another model's or
  wrote without `post_save`). For
  a multi-table child, naming an ancestor's key (its primary key or the
  parent link), which would update the ancestor's row, is refused the same
  way, and a key value the field cannot take is the same 400 rather than a
  500 (also for a workflow built with `schema_out=`: such a key is refused
  before the proposed state is read). A create of a new natural key is
  unchanged. Also listed under Breaking. The after-save check sees the
  workflow model's own row only: a multi-table create whose `save` writes
  onto a stored ancestor row (a natural-key parent row stored
  concurrently between the create's lookup and its save, or a route's
  `save` that sets the parent link itself) is not yet refused (follow-up
  `checked-create-mti-parent-race`), nor is a create naming a stored
  composite primary key by its member fields (named as `pk`, a tuple, it
  is looked up) before its save, nor a free key of a primary key
  the database fills by other means than an `AutoField`-family field
  (follow-up `checked-create-db-filled-keys`).
* **Security: a checked update never writes another row through a parent
  key.** An update through `ModelWorkflow.write` or `.save_checked` relied
  on scoped-rbac's `PrimaryKeyChanged`, which compares the model's own
  primary key only. For a multi-table child whose parent key is not its
  own primary key (a child declaring a primary key of its own, or the
  second parent of multiple inheritance), `values` naming that parent's
  key (its primary key, or the parent link by name or `attname`) with
  another row's key made Django's save write the parent's row at that
  key: a user who may update the child in one context overwrote a parent
  row in another and moved it into theirs, and every check passed. An
  update naming any key of the row with another value than the stored
  one is now refused before the save (`RequestFieldsInvalidError`, 400,
  keyed by the name used), nothing written or sent; a key echoed back is
  accepted. Also listed under Breaking. A checked create had the same
  hole through `pk`: Django's `Model.pk` setter also sets each parent's
  key whose link is not the primary key, so a create of such a child
  naming `pk` with a stored parent's key passed the create's key refusal
  (which read `pk` as the child's own key only) and its save overwrote
  that parent's row and moved it into the creator's context. `pk` now
  names each of those keys too: one the database assigns is refused
  before any lookup, a natural one is looked up on its own model, the
  same 400 as any other key named. A key given as a model instance (a
  parent link by its name) is read as Django's descriptor sets it, the
  instance's value of the field the link targets, not its `pk`: a
  subclass instance with a primary key of its own (a `Booklet` of code
  "5" and number 7 as a `Volume`'s `catalog_ptr`) set the link to 7
  while the checks read 5, caught only after the save (`PrimaryKeyChanged`
  on an update, a 500 on a create); it is now the 400 before it.
* **Security: a checked save's workflow check is decided on the row as
  stored.** `ModelWorkflow.save_checked` computed the prior and proposed
  states, the contexts and the hiding of a refusal from the route's
  `instance` once the stored columns were copied onto it, so its cached
  related objects, prefetches or plain attributes that are no column (an
  `rbac_contexts`, which scoped-rbac's `object_contexts` reads before the
  column) could decide the transition: a move out of
  a context whose policy refuses it could be checked under another
  context's policy, or a refusal not hidden from a user who may not read
  the stored row. Every input is now read from the row as read again
  under `select_for_update`, a fresh instance, and `instance` (in
  `delete_checked` too) loses its cached related objects and prefetches
  (see the Breaking change on what `state_of` sees). The new
  `ModelWorkflow.write` and `.delete` also make the RBAC object check on
  that locked row, never on the route's instance.
* **The studio bound to an API version serves that version's types only.**
  Its type pages for a type only another API serves (an unversioned one
  beside the version) answered 200; they answer 404, as the UI's pages do,
  and its type browser lists only the types the UI serves in the version
  (so it hides a type the UI refuses, a custom `viewset_class` say). Each is
  named by the slug the version serves it under: a type the version serves
  under a slug of its own (not the stored row's) has its type page, strip and
  browser entry at that slug, none at the row's. The studio's type catalog
  (`ui-type-catalog/all/`), served by a version, likewise lists only the types
  that version serves (not one only an unversioned API beside it serves),
  under its slugs, and served by the version the UI binds to, only those the
  type browser lists (follow-up `studio-catalog-under-version`). Outside a
  version binding the studio is unchanged.
* **A bare `str` from a governed model's `contexts_for` is one context.**
  The workflow check, a create's authorization and a save that skipped the
  check (logged) read it as one context, not one per character.
* **`api_route_name` and `api_reverse` find a nested API's routes.** Given
  a request an API serves under an outer namespace (`/x/v2/...` in
  `x:scrud-v2`, or an unversioned API in `a:b:inner`), they answer the name
  in the full namespace the request was resolved in
  (`x:scrud-v2:<slug>-<kind>`) and its path, where they answered `None` and
  raised `NoReverseMatch`. An API outside any outer namespace is unchanged.
* **An API under an outer namespace serves its HTTP Schema Resources and
  docs** (follow-up `ninja-hsr-link-targets`), versioned or not:
  `path("v1/", include(([path("api/", api.urls)], "v1")))` no longer
  answers 500 on its HTTP Schema Resource links, and its interactive docs
  and OpenAPI document reverse under the outer namespace.
* **Nested unversioned APIs are recognised as serving.** A request resolved
  under an outer namespace (`a:b:scrud`) is found to be the API's, so its
  links stay in that API.
* **A link that falls back across namespaces is no longer silent**
  (follow-up `ninja-namespace-fallback-logging`): an error within a
  version, a DEBUG record outside one.
* **A checked update echoing its key in another form is accepted.** A
  `ModelWorkflow.write` or `.save_checked` update whose `values` echo the
  row's primary key in another Python form than the field's (`"7"` for
  `7`, a UUID primary key as its JSON text, as a body carries it), or a
  multi-table child's parent key that way (Django's save copies it onto
  the child's link, its primary key), was refused after the save by
  scoped-rbac's `PrimaryKeyChanged` (a 400, rolled back, once the UPDATE
  had run and synchronous `post_save` receivers had fired), which
  compares the saved object's key as it is. The object the route's
  `save` returns is now given the stored value of each key it holds
  equal to the stored one in another form, so the update is accepted; a
  key the `save` itself changes to another value is still refused.
* **A failed registration's pending row write no longer reverts a
  corrected one's row.** A registration whose row write hit a database
  error (the database unreachable while a URLconf was imported) is left
  pending, to write the row on the type's next read. When that
  registration, or its `api()` build, then failed (a router factory
  raising, say), the pending write stayed, and the next read of the type
  (by its slug, or by a version by its IRI) wrote the failed schema over
  the row a corrected registration had stored since. It is now dropped
  with the failed registration's claim, or with its label when a
  version's failed first build is forgotten; a standing registration of
  the type stays pending in its place, and a registration of a stored or
  computed type (not a built-in type's) that stores the row drops the
  type's writes pending by the row's slug or IRI once its transaction
  commits. A read already running the failed write in another thread
  still writes it (follow-up `failed-build-leftovers`).

## 0.18.0

This release reworks workflow decisions. A write's workflow check now
produces a `WorkflowDecision` that the save receives as it was authorized,
and `scrud_post_save` sends it. A context the write leaves is reported as
the transition taken there. Superusers override a policy that would refuse
their write. Workflow actions can run per transition and know who acted, and
an opt-in transactional outbox records writes. Some of these changes are
breaking: read Breaking changes before you upgrade.

### Breaking changes

* **A context a write leaves is reported as the transition authorized
  there, with `leaving`, not `__LEAVE__` (#36).** On every path (checked
  writes, saves that skip the check, own models), `transition_data` and
  `transitions` report a context the write leaves as the ordinary transition
  from the stored content under that context's policy (such as `submit` or
  `__SAME_STATE__`), with `TransitionData.leaving` (and
  `ContextDecision.leaving`) true. An unchecked save that leaves a context
  whose stored content is in no state there now reports `None` with a logged
  error, not `TransitionData(None, None, "__LEAVE__")`. `LEAVE` stays
  importable but is never reported.
* **`TransitionData` refuses inconsistent fields (#22).** It raises
  `ValueError` for `__INITIALIZE__` with a `prior_state`, without a
  `proposed_state` or with `leaving`; `__SAME_STATE__` with unequal or missing
  states; a policy transition without both states; and any other name that
  starts with `__`. `__LEAVE__` still constructs with no `proposed_state`.
  `TransitionData` gained the keyword-only field `leaving`.
* **Superusers override the workflow policy where it would refuse (#31).**
  An active superuser's write that a context's policy would refuse (content
  in no state or in several, a transition the policy lacks,
  `restrict_update`, a create or move in in no initial state), in any
  context the write concerns, including those it enters or leaves, is saved
  (200 or 201, not 400) and reported there as the transition
  `__OVERRIDE__`, with the overridden error in the `ContextDecision`; each
  such context is logged as a WARNING on the `scrud_django.workflow` logger
  when the save applies it. A superuser's valid write is still reported as
  its real transition. JSON Schema validation, the RBAC checks and the
  type's own hook checks (asked about `__OVERRIDE__`) still apply. Tests or
  code that relied on a superuser being refused by a workflow policy must
  use a user who is not a superuser. See the README's "Workflow policies".
* **Stored content that is JSON null is an update from no state, not a
  create.** A save of a resource whose stored row holds JSON null (or
  non-object content stored before 0.12.0) is reported as an update from no
  state in the default context where a policy applies (`transition_data` is
  `None`, and a WARNING is logged), not as a create (`__INITIALIZE__`): a
  receiver keyed on `__INITIALIZE__` no longer sees such a save.

### Added

* **`__OVERRIDE__` (#31).** `scrud_django.workflow.OVERRIDE`, a reserved
  transition name (in `RESERVED_TRANSITIONS`) whose `TransitionData` takes
  any states (each the one state the content is in, else `None`);
  `ContextDecision.overridden` (the workflow error a superuser's write
  overrode) and `ContextDecision.override`; `WorkflowDecision.overrides`
  (the contexts overridden); `scrud_django.core.authz.is_workflow_superuser`.
  See the README's "Workflow actions".

* **`scrud_post_save` carries the workflow check's `decision`.** The new
  keyword argument is a `scrud_django.core.decisions.WorkflowDecision`
  (immutable: the type IRI, the stored pk, the actor, `checked`, snapshots of
  the stored and proposed content, the contexts after and a `ContextDecision`
  per context concerned). A checked API or UI write sends the decision the
  check authorized as it was made, so its `transition_data`,
  `transition_error` and `transitions` are no longer computed again (a policy
  that changed between the check and the save does not change them); a save
  that skipped the check, or whose content was not the checked content, sends
  a computed decision with `checked` false. See the README's "Workflow
  actions". The decision types live in the new `scrud_django.core.decisions`.

* **`on_transition` workflow actions (#20).**
  `SCRUD_WORKFLOW_ACTIONS[type_uri]["on_transition"]` maps a transition name
  (the reserved `__INITIALIZE__`, `__SAME_STATE__` and `__OVERRIDE__`
  included) to an action. Each distinct transition a write's decision took
  runs its action once, on commit, after `on_save`, with `transition` and
  `contexts` (where it was taken) added to the signal's keyword arguments. A
  failure is logged as `on_transition[<name>]` and never fails the write. The
  new check `scrud_django.E012` reports a malformed entry, and `E008` accepts
  the `on_transition` key.

* **`scrud_post_save` and `scrud_post_delete` carry the acting `user`;
  `scrud_post_save` carries `prior_content` (#20).** `user` is the request's
  authenticated user (`None` for an anonymous request or unknown actor);
  `prior_content` is the stored content before the write (`None` for a
  create). The new context manager `scrud_django.core.signals.acting_as(user)`
  names the actor of server code's saves and deletes; an API or UI write
  names the request's user for every save it makes, those of its receivers
  and of the type's `after_write` and `after_destroy` hooks included. See
  the README's "Workflow actions".

* **The opt-in transactional outbox, `scrud_django.outbox` (#20).** Add the
  app to `INSTALLED_APPS`, migrate, and set `SCRUD_OUTBOX["TYPES"]` (type URIs
  or `"__all__"`) and `SCRUD_OUTBOX["DELIVER"]`: each write of a listed type
  stores an `OutboxEvent` (transitions, actor, content and prior content) in
  its own transaction. `manage.py scrud_outbox_send [--batch N]` and
  `scrud_django.outbox.send_events(deliver, batch=100)` deliver the events at
  least once, so `deliver` must be idempotent. The new checks
  `scrud_django.W010` (installed with no `TYPES`) and `E013` (a malformed
  `SCRUD_OUTBOX`) report its configuration.

### Changed

* `core.workflow.workflow_check`, `core.writes.validate_write` and
  `core.transitions.transitions_between` return a `WorkflowDecision` (they
  returned a list of (context, policy, `TransitionData`) and the
  `Transitions` named tuple).
* `scrud_django.core.transitions.Transitions` is an alias of
  `WorkflowDecision` kept for compatibility, and no longer a `NamedTuple`: it
  cannot be unpacked and has no `_replace`.
* Overriding `ResourceMixin.get_transitions` or `get_transition_data` now
  affects only saves without a matching checked decision (a save that
  skipped the check, or whose content differs from the checked content).
* `core.workflow.transition_for` is removed: use
  `core.decisions.context_transition`.
* `StoredPolicyReference` compares and hashes by the stored policy's
  `(pk, etag)` (it compared by identity), so two reads of an unchanged
  policy are equal.

### Fixed

* **A `scrud_workflow` grant no longer blocks moving a resource out of a
  context without a workflow policy (#4).** Leaving such a context asks
  nothing there, as the README says: a writer whose only grant there is
  conditioned on `scrud_workflow` may now move the resource out (200), as a
  writer with no grant there already could; it was a 403. The contexts a
  write keeps or moves the resource into are asked as before, and a context
  with a policy authorizes the transition taken there as it is left (#36).
* **Workflow actions run for the writer whatever commits the transaction.**
  `on_save`, `on_delete` and `on_transition` actions run, on commit, inside
  `acting_as` for the actor named when the write was made, so the saves
  they make report that user. Before, they saw the writer only when the
  write's own transaction was the outermost one; under `ATOMIC_REQUESTS`, a
  caller's `atomic` or a test's transaction they saw no one (or whoever was
  named when the outer transaction committed).

## 0.17.0

This release makes django-ninja the default front end: `scrud_django.urls`
serves the ninja API, django-ninja is a base dependency, and Django REST
framework moves to the `drf` extra (`scrud_django.drf.urls`), answering as
before. The htmx UI leaves the API: `/api/` is JSON only, and the UI app is
mounted at `/` like any Django app. Apps' own Django models get the workflow
through ninja. Most of these changes are breaking: read Breaking changes and
the README's "Migrating to 0.17.0" sections before you upgrade.

### Breaking changes

* **`scrud_django.urls` serves the ninja API.** `include("scrud_django.urls")`
  now mounts `scrud_django.ninja.api(types=[])` (namespace `scrud`: the
  built-in types, the UI's and the studio's when their apps are installed,
  the service catalog, scoped-rbac's role routes and the collection
  documents) and `scoped_rbac.semantic_urls` at `semantic/`. To stay on DRF,
  install `scrud-django[drf]` and include `scrud_django.drf.urls` instead
  (with `hsr_urls()`, as before); DRF registrations of your own types
  (`registration.resource_types(...)`) left beside `scrud_django.urls` fail
  every request (500), and the new system check `scrud_django.E011` reports
  them. An app building its own `api()` includes it instead of
  `scrud_django.urls`, not beside it: Django reverses a URL namespace within
  its first include only, so the second scrud API in one namespace fails
  every request (500), and the new system check `scrud_django.E010` reports
  it. `REST_FRAMEWORK` settings no longer apply to `/api/` (only
  `URL_FORMAT_OVERRIDE` is read, and, with DRF installed,
  `NON_FIELD_ERRORS_KEY`; `DEFAULT_VERSIONING_CLASS` stops applying):
  `DEFAULT_AUTHENTICATION_CLASSES` (Basic and token clients are anonymous
  and the session's user is the user, so a token-only API accepts session
  cookies; keep those clients with
  `SCOPED_RBAC["NINJA_USER"] = "scrud_django.drf.auth.drf_user"`),
  `DEFAULT_THROTTLE_CLASSES` and `DEFAULT_THROTTLE_RATES` (the API is not
  rate limited: stay on DRF, or build your own `api(throttle=[...])` with
  ninja's throttles); while a scrud ninja API is routed, the new system
  check `scrud_django.W008` warns about `DEFAULT_THROTTLE_CLASSES`, and
  about authentication classes other than DRF's default pair without a
  `NINJA_USER` hook. Nor do `DEFAULT_RENDERER_CLASSES` (no browsable API; JSON
  whatever `Accept` asks), `EXCEPTION_HANDLER` (scrud's problem details,
  not a handler of your own) and, on scoped-rbac's role routes,
  `DEFAULT_PERMISSION_CLASSES` (the grants are asked as `IsAuthorized`
  asks them) apply. A branch's JSON, which a published prefix gave before 0.17.0,
  is the studio's `/api/ui-branch-items/<branch>/`. The ninja API's HTTP
  Schema Resources need `SCRUDFUL["BASE_URL"]` (those with relative links
  fail, 500, without it), which the new system check `scrud_django.W009`
  reports. Leaving DRF without the `drf` extra, remove `rest_framework`,
  `rest_framework.authtoken` and `django_filters` from `INSTALLED_APPS`, the
  `REST_FRAMEWORK` setting and the `include(hsr_urls())` of
  `scrudful.rest_framework` (the ninja API serves its own HTTP Schema
  Resources), or a clean install fails at startup (`ModuleNotFoundError`).
  See "Migrating to 0.17.0: the switch to django-ninja" in the README.
* **django-ninja is in the base install; DRF is the `drf` extra.** A project
  that serves the API through Django REST Framework installs
  `scrud-django[drf]` (django-scoped-rbac[drf], scrudful[drf],
  djangorestframework and django-filter); `pip install scrud-django` no longer
  brings DRF. The `ninja` extra stays as an empty alias so 0.16 requirement
  files keep installing.
* **The UI is its own app, served at the site root, and `/api/` is JSON only.**
  Include `scrud_django.ui.urls` last in the root URLconf with no namespace
  argument (`path("", include("scrud_django.ui.urls"))`): it serves a page at
  `/<slug>/` and `/<slug>/<pk>/` for each type the UI serves (route names
  `scrud_ui:list` and `scrud_ui:detail`), the CSS and JS files, and the studio
  at `studio/` (namespace `scrud-studio`): drop your own
  `include("scrud_django.ui.studio.urls")`. `/api/` no longer answers the UI's
  HTML (DRF's browsable API still answers a browser's `Accept` on DRF; ninja
  answers JSON). See "Migrating to 0.17.0: the UI app" in the README.
* The UI's htmx writes go to the UI's URLs and answer HTML (the re-rendered
  frame, the refused-PUT form, the 412 and 409 reload), not to `/api/`.
* A published branch's prefix serves only the UI: there is no JSON under a
  prefix. JSON is at `/api/`, where `Scrud-UI-Branch` or `ui-branch` selects a
  branch within `main`'s tree only.
* A branch cannot be published at the UI's base `/` (400; the check
  `scrud_django_ui.W001` warns about a stored one). `/` is always `main`'s UI,
  so a site that used a restricted branch at `/` as a whole-site gate loses it.
* UI pages and the studio authenticate with Django's session user only: DRF's
  Basic and Token authentication no longer apply to them. Tests of pages use
  `client.force_login(user)`, not DRF's `force_authenticate`.
* CSRF is enforced on page and studio writes even without `CsrfViewMiddleware`;
  an anonymous tokenless POST gets Django's CSRF 403. `OPTIONS` on a page or a
  studio endpoint is a 405 with `Allow`. A page sends no `Link` header. The
  JSON body of a page's write is subject to `DATA_UPLOAD_MAX_MEMORY_SIZE`
  (follow-up `ui-page-body-size-limit`).
* A computed type registered only with a DRF `viewset_class` (no `compute=`)
  has no UI page and cannot be embedded.
* On DRF, the UI refuses a type registered with a custom `viewset_class` (any
  but `ResourceViewSet`, `ResourceViewSetGenericFilter`, the document types'
  own and `ComputedResourceViewSet`, or the `content_filter=True` variant of
  one), whose `IsAuthorized` subclasses, compositions and methods the core
  never asks: its pages answer 404, as for a slug the UI does not serve, its
  embeds are refused, prefixes do not claim it and a studio preview of one of
  its resources is a 404. So is a type whose API routes were not built by
  registration: routed by hand, or wrapped in a decorator. The system check
  `scrud_django_ui.W003` names each such type, whether registered in the
  process or only stored and routed in the URLconf. To serve it, declare its rules as both `checks=` and
  `object_checks=`, or register it with `ui_authorization="core"` when the
  viewset adds no authorization of its own (the core's checks are complete
  for it). The UI never shows more than the API.
* In stored component templates, `in_mount(...)`, `embed(...)` and `api_url(...)`
  with `/api/` paths keep working (they are mapped to the UI), but a raw
  `hx-get="/api/..."` expecting HTML now gets JSON.
* **The DRF adapter moved to `scrud_django.drf`.** Its modules are
  `scrud_django.drf.views`, `.computed`, `.filters`, `.paginations`,
  `.permissions`, `.renderers`, `.serializers` (with the serializer mixins),
  `.requirements` (was `scrud_django.drf_requirements`), `.validators`
  (`WorkflowValidator` and its helpers), `.mixins` (was
  `scrud_django.mixins.view_mixins`), `.ui` (the UI types' viewsets, was
  `scrud_django.ui.views` and `scrud_django.ui.branches.views`),
  `.exceptions` (`scrud_exception_handler`, `as_drf`, `drf_errors`) and
  `.urls` (the DRF routes, which `scrud_django.urls` served until this
  release). The old
  paths keep working for this release as deprecated aliases: importing one
  (or, for `scrud_django.exceptions` and `scrud_django.validators`, which keep
  their neutral names, and `scrud_django.computed`, reading one of the moved
  names) gives the moved objects themselves and raises a
  `DeprecationWarning` naming the new path, once. `scrud_django.computed`'s
  neutral helpers (`computed_etag`, `computed_answer`, `computed_link`,
  `not_modified`) moved to `scrud_django.core.computed` and resolve without
  DRF. Set `REST_FRAMEWORK["EXCEPTION_HANDLER"]` to
  `"scrud_django.drf.exceptions.scrud_exception_handler"`; the old value still
  resolves, with the warning. `scrud_django.drf` raises an `ImportError`
  naming `scrud-django[drf]` when DRF is not installed. See "Migrating to
  0.17.0: the DRF adapter" in the README.

### Added

* `scrud_django.drf.auth.drf_user`, an opt-in `SCOPED_RBAC["NINJA_USER"]`
  hook (`"NINJA_USER": "scrud_django.drf.auth.drf_user"`) that authenticates
  a ninja request with DRF's authentication classes
  (`DEFAULT_AUTHENTICATION_CLASSES`, or the `SCRUD_DRF_AUTHENTICATION`
  setting, a list of classes or dotted paths), so a Basic or token client of
  the DRF routes is the same user on ninja and is refused alike (a wrong
  credential is a 401 as DRF answers it, uniform errors on or off, with the
  first authenticator's `WWW-Authenticate` challenge as on DRF; any other
  error an authenticator raises is answered as DRF answers it). A session
  user's write is CSRF-checked as DRF's `SessionAuthentication` checks it
  (403 `CSRF Failed: ...`); Basic and token clients need no CSRF token. One
  stricter difference: with Basic or token authentication before the
  session's, the session user's own credentials sent with its cookie are
  CSRF-checked on ninja, not on DRF. Pinned against the DRF routes in
  `tests/test_ninja_auth.py`.
* A `ScrudException` can carry headers of its answer
  (`ScrudException.answer_headers`), which both front ends send.

* An app's own Django models can be served through ninja with scrud's
  workflow: `scrud_django.ninja.workflow_check(iri, *, model, schema_out=None,
  state_of=None, contexts_for=None)` returns a `ModelWorkflow` (`save_checked`,
  `delete_checked`, `covering`, `covered`) that composes with scoped-rbac's
  ninja blocks in a hand-written router. A write locks the row, checks the
  workflow policies of the model's IRI, and sends `scrud_post_save` (and a
  delete `scrud_post_delete`) and runs `SCRUD_WORKFLOW_ACTIONS` on commit. A
  save of the model outside the toolkit logs a warning on
  `scrud_django.workflow`, as a resource's does. The system check W006
  accepts such an IRI. See "Your own models with workflow (ninja)" in the
  README and `demo/articles/`.
* `scrud_django.core.signals` (the signals and `WorkflowActionCall`) and
  `scrud_django.core.transitions` (`Transitions`, `transition_in`,
  `transitions_between`, `log_skipped_check`, `govern`, `governed_type_iris`,
  `checked_save`), framework neutral and not tied to `Resource`.
* The UI app's pages (`scrud_django.ui.pages`, routed by
  `scrud_django.ui.urls`): plain Django views reading and writing through the
  framework-neutral core, which the embeds and the studio's endpoints use too
  (no more in-process viewset dispatch). `render_html` is the neutral renderer
  they call; `ScrudHTMLRenderer` and `scrud_django.ui.dispatch` are gone.
* The UI's types' viewset behaviour is core hooks on `core.types.TypeOptions`,
  so the core alone can read and write them.
* `ui_authorization="core"` on `registration.json_resource_type` and
  `registration.computed_resource_type` (`core.types.TypeOptions.ui_authorization`),
  declaring the core's checks complete for a type served by a custom
  `viewset_class`, so that the UI serves it; `core.types.mark_route`, with
  which registration (`registration.drf_only_authorization_of`) and the ninja
  `api()` mark the views they build, `core.types.drf_only_authorization(slug,
  view)`, what of a route's view the core does not ask (`None` when nothing,
  or when the type opts in), and `scrud_django.ui.pages.refusal(slug)`; and
  the system check `scrud_django_ui.W003`. The UI's types declare it.
* The UI serves the types a scrud ninja `api()` routes, as it serves DRF's: a
  registry of where each front end named a type's API routes
  (`scrud_django.core.urls.note_api_routes`, which registration fills with no
  namespace and `api()` with its `urls_namespace`; `api_route_name`,
  `api_reverse`, `api_namespaces`, `api_slugs`) gives the UI its pages,
  embeds, prefixes, studio links and the API's base in a ninja-only project.
  `core.urls.absolute_reverse` falls back to those namespaces, so a UI page's
  `Location` and item hrefs reverse there too, but never from a request an
  API serves (DRF's routes outside any namespace included): its links stay
  within that API.
* The ninja `api()` serves the UI's types (`ui-components/`,
  `ui-stylesheets/`, `ui-css/`, `ui-js/`, `ui-branches/`,
  `ui-branch-versions/`, `ui-pushes/`) when `scrud_django.ui` is installed,
  and the studio's computed types when `scrud_django.ui.studio` is too,
  answering as their DRF routes do (`api(ui_types=False)` leaves them out).
  Their specs are `scrud_django.ui.types.ui_type_specs()` and
  `scrud_django.ui.studio.computed.studio_computed_type_specs()`, which the
  DRF routes register too. `registration.json_resource_type_spec` takes
  `options=` (a `TypeOptions`: write and read hooks, `methods`), merged with
  `checks`, `object_checks` and `content_filter`. A ninja type whose
  `TypeOptions.methods` leave a method out routes none for it (scrudful's
  405, before any authorization, as DRF's view answers it), and a GET of an
  item answers what its reader gets (the type's `read_view`). A studio
  computed answer's links, and `api_reverse(..., request=)`'s, are the
  serving API's alone (none when it does not route the type).
* The system checks `scrud_django_ui.W004`, naming each registered type with
  no API route the UI reads (none named `<slug>-list` or `<slug>-detail`
  outside a URL namespace or in a ninja `api()`'s), and
  `scrud_django_ui.W005`, naming each type whose slug is one of the UI app's
  own route segments (`ui-css-files`, `ui-js-files`, and `studio` with the
  studio installed), whose routes shadow its pages.

### Changed

* `scrud_django.ui.types`' per-type registration functions
  (`ui_component_resource_type()` and the others) and their module-level
  caches are removed: register the UI types with `ui_type_specs()` (each
  `spec.register()`), or route them with `ui_resource_type_urls()` on DRF.
* `scrud_django.scrud_signals` is now an alias of `scrud_django.core.signals`:
  the same objects, so existing imports and receivers keep working.
* `ResourceMixin.get_transitions` computes each context's transition with
  `scrud_django.core.transitions.transition_in` (through
  `transitions_between`), no longer `ResourceMixin.transition_in`: a subclass
  that overrides `transition_in` no longer changes the transitions
  `scrud_post_save` reports.

## 0.16.0

This release adds the optional UI app, `scrud_django.ui` (components,
branches and the studio), a framework-neutral core, `scrud_django.core`,
and a django-ninja front end, `scrud_django.ninja` (a preview; DRF stays the
default). Some changes refuse configurations or requests 0.15.0 accepted:
work through Upgrading before you deploy it.

### Added

* An additive django-ninja front end, `scrud_django.ninja` (a preview; the new
  optional extra `ninja`, `scrud-django[ninja]`).
  `scrud_django.ninja.api(types=[...])` returns a `NinjaAPI` serving the
  built-in types, your types, the service catalog, scoped-rbac's role routes
  and the collection documents, with the statuses, headers and bodies of the
  DRF routes (DRF's content negotiation with its default renderers included:
  its 406, its `?format=` 404 and `Accept: ...; indent=N`, but never HTML), errors included whatever
  `SCOPED_RBAC["UNIFORM_ERRORS"]` is, when the API is built or for a request:
  problem details while it is on, DRF's native `{"detail": ...}` bodies (a
  computed type's `compute` refusing with an empty message, or a list or dict,
  included) while it is off, but for a role or role assignment body failing
  validation, which stays a problem (follow-up
  `ninja-role-validation-native`). It serves no `docs/` or `openapi.json`
  unless given `docs_url=` and `openapi_url=`. It takes no `auth=`, takes a
  `urls_namespace` (distinct for each API in a process), and needs
  `include("scoped_rbac.semantic_urls")` in a ninja-only URLconf. A router you
  add to it carries its own `auth=` or scrud's entry checks
  (`router.add_decorator(scrud_django.ninja.entry.entry, mode="view")`). UI
  and studio types are not served on it yet, and `scrud_django.urls` is still
  DRF. See "django-ninja (preview)" in the README.
* `registration.TypeSpec` and the functions `json_resource_type_spec`,
  `computed_resource_type_spec` and `built_in_type_specs`: a resource type as
  every front end registers it, without a front end's routes.
  `json_resource_type` and `computed_resource_type` are unchanged. A
  `TypeSpec` is keyword-only, frozen and hashable, with five public fields
  (`kind`, `resource_type_uri`, `slug`, `options`, `document_media_type`);
  the rest of what stores its row is private, so the IRI and slug are
  single-sourced and `dataclasses.replace(spec, slug=...)` cannot split a
  spec's hooks from its stored row. A spec that contradicts itself (an
  unknown `kind`, a computed type without `options.compute` or a json one
  with it, a computed type with a hook but `compute`, an empty or non-string
  slug or IRI, a plain type with a built-in type's IRI or slug, a
  `document_media_type` outside `registration.DOCUMENT_MEDIA_TYPES`, hooks
  on a built-in type) raises
  `ImproperlyConfigured`, and `TypeOptions.compute` must be callable. The
  helper functions return a private subclass (its `repr` shows
  `_BuiltTypeSpec`); two specs are equal only when built the same way.
  `json_resource_type_spec(uri, slug, *, ...)` takes its other arguments by
  keyword only and no `indexing_policy_resource` (see
  `json-resource-type-indexing-policy` in the follow-ups).
  `ResourceTypeRegistration(build_urls=False, viewset_class=...)` raises
  `TypeError`, and so does
  `ResourceTypeRegistration(build_urls=False).register_urls()` (it was
  `AttributeError`); `core.lists.ListPage` refuses a size or number below 1 or a
  negative count; `core.urls.first_absolute_reverse` refuses a bare route
  name given as a string.
* `scrud_django.ninja.api()` refuses, before registering anything
  process-wide, an element of `types=` that is not a `TypeSpec`, two types
  with one slug or IRI, and a slug that is one of the API's own route
  prefixes (`ImproperlyConfigured`/`TypeError`). `entry` refuses
  `mode="operation"` when the router is mounted (`add_router`), and resolves the user of a real
  OPTIONS (not of a CORS preflight). Importing `scrud_django.ninja` with
  django-ninja installed but failing to import raises ninja's own error,
  not "needs django-ninja".
* How ninja authenticates: scoped-rbac's `resolve_user` (the
  `SCOPED_RBAC["NINJA_USER"]` hook, else `request.auth`, which only a router
  you add with its own `auth=` sets, else the session),
  not DRF's `DEFAULT_AUTHENTICATION_CLASSES`. A Basic or token client of a
  DRF project is the anonymous user on ninja unless a `NINJA_USER` hook maps
  it; the README has an example for Basic credentials.
* `scrud_django.ui`, an optional app (add it to `INSTALLED_APPS` and install
  the new `ui` extra, `scrud-django[ui]`, which adds Jinja2) that serves every
  resource URL as `text/html`, chosen by `Accept: text/html`, rendered on the
  server exactly as the viewer is authorized. Templates (UI components, Django
  or sandboxed Jinja2) and CSS-like stylesheets that select them, layered per
  RBAC context, are stored as resources of two new types, `UIComponent` and
  `UIStylesheet`. Resources are edited in the browser with htmx 2.0.4 and
  `scrud-ui.js` through ordinary JSON PUTs. See the new UI page of the
  documentation, and the `seed_todo_demo` command of the demo project.
  The known limitations are in the follow-ups under the `ui-` names.
* A framework-neutral core, `scrud_django.core`: the domain logic of the
  resource views (authorization requirements, workflow checks, body checks,
  URLs, list queries and preconditions, writes, post-save checks, reads and
  `Allow`) as functions of a plain Django request, with no import of
  `rest_framework`, `django_filters` or scoped-rbac's DRF modules (a test
  enforces it; `scrud_django.exceptions`, which it imports, loads
  `rest_framework.exceptions` when DRF is installed). The DRF views are
  adapters that delegate to it for the pieces they call, and every status,
  header and body they answer is unchanged, but for the overrides listed
  under Upgrading. The item-level facade of `scrud_django.core.resources`
  (`check_request`, `load_for_read`, `object_readable`, `readable_content`,
  `allowed_methods`, `check_object`, `readable_queryset`, `validate_write`,
  `create`, `update`, `destroy`) is not called by the DRF views; its tests
  (`tests/test_core_*`, with a parity harness, `tests/test_core_parity.py`)
  pin it against the DRF routes. It asks a route's request check
  (`check_request`) before it looks anything up, as the DRF route asks its
  permissions before `get_object()`: `readable_queryset` of a GET or HEAD
  the list grant (each grants leaf asked as its list type, `http.GET` on
  it, as DRF names the list type; a write's list validators are governed
  by the write's own check), `load_for_read` the method's check (with the `body=` it is given,
  else as `Allow` checks a PUT, without one), and `validate_write` the
  write's check with its body, each refusing with `AccessDenied` (403):
  for a missing item and an existing one alike, and before any validation
  of the body. Those of its functions that decide access by a requirement
  (`check_request`, `load_for_read`, `object_readable`,
  `readable_content`, `allowed_methods`, `check_object`,
  `readable_queryset`, `validate_write`, `create`, `update`, `destroy`
  without a `check`, and
  `scrud_django.core.writes.save_checked` without a `recheck`) raise
  `ImproperlyConfigured` for one that asks no grants (empty, a type's hooks
  only, or an `AnyOf` with an option of hooks only) rather than allow every
  requester. Only a leaf of a trusted class (`GrantsLeaf`, the DRF
  adapter's `ViewLeaf`, a subclass of either that overrides neither
  `has_context_permission` nor `reads_each_context`, or one registered with
  `scrud_django.core.requirements.register_grant_asking_leaf`) counts as
  asking the grants; beside a leaf of any other class but a type's hooks
  (which count as asking none, and get none asked beside them; a subclass
  of `HookLeaf`, or an instance, overriding `contexts_for` or a `has_*`
  check is no type's hooks) the core asks them itself, whatever that
  leaf's `reads_each_context` says. And
  `validate_write` requires a `requirement=`, whose type's hooks are the
  checks that may refuse a transition. The workflow check
  (`scrud_django.core.workflow.workflow_check`) takes its write as a
  `Create(proposed)` or an `Update(prior, proposed, readable, stored_pk)`
  (`write=`; anything else, a delete included, is a `TypeError`): an
  update's stored content is a mapping or `NULL_CONTENT` (`prior_from`;
  `prior_of` for a `Resource`, whose content that is JSON null or not an
  object is `NULL_CONTENT`), never `None`, so null content is never
  checked as a create. An `Update` requires `readable`, whether the
  requester may read the stored resource: an update's workflow error is
  hidden when it says not (`validate_write` of an update raises
  `TypeError` without one). `validate_write` (so `create` and `update`)
  refuses a body that is not a JSON object once the request and object
  checks pass, as the DRF routes do: a 400
  (`scrud_django.exceptions.RequestBodyNotAnObjectError`, with the body
  DRF answers). The workflow check first removes any mark an
  earlier check left on the request, so one that fails leaves none, on DRF
  too. The facade's `create` and `update` always validate the body they
  save themselves (`validate_write`, an update's errors hidden
  unless the stored resource is readable). One validation authorizes one
  write: the workflow check's mark names the type the post-save check
  names and the resource written (none for a create), and the save that
  uses it consumes it, whether it succeeds or fails, so a grant
  conditioned on `scrud_workflow` allows neither a second save on the
  request nor a save of another resource. An `AnyOf` option of the
  facade's (DRF's `|`) allows an object only when each of its entries
  allows the request (`has_permission`) and then the object, as DRF's `|`
  asks them (`check_object`, and the object checks of `readable_content`
  and `readable_queryset`; the DRF views' own are unchanged), and
  `validate_write` (so `update`) of an update asks the object check of the
  stored resource with the body, as DRF's `get_object()` asks it, whether
  or not the caller loaded it with `load_for_read`: a writer cannot move a
  resource out of a context where they may not write it, nor, through an
  `AnyOf`, where only another option's request check allows. For a
  `WorkflowPolicy`, `validate_write` (so `update`) also asks the
  every-context check (`core.writes.check_every_context_of_policy`). A
  `validate_write` first removes any mark an earlier validation left on
  the request, so one that fails leaves none for a save to use. A type's
  hooks are asked in a route's request check after the other entries and
  where `scrud_workflow` refuses, as the DRF route asks them
  (`check_request_hooks`) once its own request check is over, and so are
  those of an `AnyOf` option where the option's request check is paired
  with its object check (`check_object`, so `validate_write`): the two
  answer alike. A front end
  runs `scrud_django.core.bodies.check_body` on a write's body before the
  facade, as DRF answers a malformed body 400 before any 403.
  `allowed_methods` lists the methods its route serves
  (`scrud_django.core.resources.served_methods`: GET alone for a computed
  type registered with `compute=`, else the item's GET, PUT and DELETE or
  the list's GET and POST), or the `methods=` it is given.
  `readable_queryset` and `list_last_modified`, which filter by a
  resource's stored contexts, raise `ImproperlyConfigured` for a
  requirement with a leaf that may read others: one whose `contexts_for`
  is not its class's (`GrantsLeaf`, a type's hooks, the DRF `ViewLeaf`
  whose permission keeps scoped-rbac's), or of any other class unless
  registered with
  `scrud_django.core.requirements.register_stored_contexts_leaf`. A
  requirement is a `scrud_django.core.requirements.Requirement`, frozen,
  whose `AnyOf` is the core's own (frozen, each option a tuple; one of no
  option, or with an empty option, is a `ValueError`):
  `Requirement.of(entries)` converts scoped-rbac's `access.AnyOf` and
  raises `ImproperlyConfigured` for one that asks no grants, and
  `core.types.requirement_for` returns one. Every facade entry point
  (`load_for_read`, `check_object`, `allowed_methods`, `readable_queryset`,
  `list_last_modified`, `check_request`, `readable_content`,
  `validate_write`, `create`, `update`, `destroy`, `save_checked` without a
  `recheck`) takes a `Requirement` or its entries, through
  `Requirement.of`: `list_last_modified` now refuses one that asks no
  grants too. `scrud_django.drf_requirements.requirement_of` returns one
  built `Requirement.unchecked` (a DRF view with no `IsAuthorized` asks no
  grants and is still served); `core.requirements.to_scoped_rbac` gives an
  `AnyOf` back as scoped-rbac's. `scrud_django.core.lists.list_queryset`
  gives the list a front end serves (for a GET or HEAD: any other method is
  a `ValueError`, as `readable_queryset` asks the list grant for those two
  alone): `readable_queryset`, then, for a type
  registered with `content_filter=`, the content filter on its query
  parameters (`content_filtered`, but the `ignored=` ones, which default to the
  list routes' ignored parameters, as for `create_list_validators`), in
  `Resource.Meta.ordering`; `page_of` gives a page of it and the count, as
  Django's `Paginator` pages it (`EmptyPage` past the last page). On MySQL
  `page_of` finds the page among the keys alone and reads its rows by key
  (`rows_by_keys`, which `StandardResultsSetPagination` calls too), so a
  row whose content is over MySQL's `sort_buffer_size` is never sorted
  (error 1038). It is the base for other front ends.
  `update` raises `TypeError` for a `None` instance, and `allowed_methods`'
  `methods=` are upper-cased and checked in `ALLOW_ORDER`, whatever the
  caller's order or case.
* Per-type hooks, honoured by every front end, on `json_resource_type`
  (`checks=`, `object_checks=`, `content_filter=`) and
  `computed_resource_type` (`compute=`). They can only refuse what the grants
  allow, and refuse superusers too (as an `IsAuthorized` subclass does). A
  hook allows only by returning `True`: any other return (`None`, `"no"`,
  `1`) refuses. The hooks of a body with `rbac_context: []` are asked in
  the default context, and a hook given an object that is neither a mapping
  nor a `Resource` raises `TypeError`; `TypeOptions` refuses a hook that is
  not callable (`TypeError`).
  `checks` govern writes only: asked of a write in each context it writes, of
  the stored resource of a PUT, PATCH or DELETE in each of its contexts, of
  the saved resource in each of its contexts and of a workflow transition in
  each context it is authorized in; a type with only `checks` lists by SQL.
  Unlike an `IsAuthorized` subclass, whose object check allows a PUT or
  DELETE when any context the resource is stored in allows it, `checks`
  must allow in every one: a resource in `["a", "b"]` whose check refuses
  `"b"` can be neither updated (not even moved to `"a"`) nor deleted (403,
  and `Allow` leaves those methods out).
  `object_checks` govern reads and objects (the detail route of every method,
  each listed resource); a refused resource is hidden (404), and a write of a
  resource they would hide is refused (403 after the save, which is rolled
  back). `content_filter` makes the list filter on its query parameters; it
  is read when the routes are built, so registering a slug again swaps the
  other hooks but not an already built route's filter. `compute` supplies a
  computed type's content without a viewset subclass. A type's hooks are
  keyed by its type IRI: registering a type again replaces its hooks (a
  different set logs a warning on `scrud_django.core.types`; another slug
  registering the same IRI must carry the very same hook objects, else
  `ImproperlyConfigured`: use module-level functions, as closures a
  factory builds in the URLconf are new objects on each import), and
  `requirement_for` takes the slug from the resource type (a different one
  is `ImproperlyConfigured`) and imports `ROOT_URLCONF` once per process,
  so a worker that never served a request still has the hooks.

* New in the core and registration, public but meant for the front ends:
  `core.resources.allowed_methods_for`, the modules `core.collections` and
  `core.computed`, `core.urls.first_absolute_reverse` and
  `absolute_reverse(namespace=)`, `ScrudServices.add_service` taking a
  sequence of route prefixes, `ResourceTypeRegistration(build_urls=)`,
  `registration.register_role_services` and `exceptions.ContentFilterError`.
  `core.create` and `core.update` take `type_iri`, which names the post-save
  check and the workflow mark. `core.resources.load_for_read`, locking for a
  write, takes a `WorkflowPolicy`'s type lock before the row lock, as the DRF
  views do, so a ninja write of a policy and a server-side write of it
  (`ResourceRegistration.update`, a bulk delete, a sync repair) lock in one
  order.
* UI branches in `scrud_django.ui`. A branch is a named set of UI components,
  stylesheets and (new) CSS items that overrides its parent branch, live or
  pinned to a version. Branches are resources (`ui-branches`, with read-only
  `ui-branch-versions` and `ui-pushes`), authorized by scoped RBAC in their own
  context. A branch can be published at a URL prefix
  (`scrud_django.ui.branches.middleware.PublishedBranchMiddleware`, after
  `AuthenticationMiddleware`), where the resource views serve the same resources
  with the branch's presentation; working branches are browsed with a header,
  a parameter or a cookie, a banner and a confirmation step. Pushes (which a
  `WorkflowPolicy` can gate), pulls with conflict detection, restores and
  per-branch versions move changes between branches. See the Branches chapter
  of the UI page and the `seed_todo_demo` command.
* The bootstrap studio, `scrud_django.ui.studio` (add the app after
  `scrud_django.ui` and include `scrud_django.ui.studio.urls`). It is a page for
  authoring a type's presentation on a working branch: a preview in a sandboxed
  iframe (no scripts), an inspector that explains which rule chose a node's
  component, "New component for this node" (a component and its rule in one
  step, in the branch's `studio` stylesheet), an editor for the branch's items,
  and pull and push. It is built on a JSON API (`sample`, `preview`, `explain`,
  `new-component`, `item`, `save-item`, `revert-item`, `pull`, `push`) that a
  self-hosted studio could use, adds no rights (every write is a request to a
  resource view as the user), and needs a signed-in user (401 otherwise). New
  problem types: `ui-studio-branch-read-only`, `ui-studio-context-unavailable`,
  `ui-pointer-not-found`. See the Studio chapter of the UI page. The demo
  mounts it at `/studio/` and seeds a working branch `alice-wip`, and the
  self-hosted studio's tree: the published root `studio` at `/workbench/`
  (`SCRUD_UI_STUDIO_BRANCH`) and its working branch `studio-wip`, with grants
  for the demo users.
* `ui-js` items in `scrud_django.ui`: a new item type shaped like `ui-css`
  (`name`, `js`, `order`, the branch fields), served at versioned, immutable
  same-origin URLs (`ui-js-files/<name>/<etag>.js`, also under a published
  branch's prefix) and linked by the page component from its `scripts` list.
  Write access is granted on `ui-js` separately from `ui-components`, and the
  branch machinery (effective items, versions, push, pull, restore, conflicts,
  revert) covers it as it covers CSS.
* A scope chain in the URL (`?ui-scope=a,b`, the header `Scrud-UI-Scope` wins)
  and a requested view mode (`?ui-mode=view`, or the header `Scrud-UI-Mode:
  view`, which wins), which can only downgrade edit mode to view mode, never
  grant it; any other mode value is a 400.
* List chrome through the cascade: the collection wrapper is chosen by a
  stylesheet rule like any node (stylesheets in context `""` only; view
  mode), so a rule can restyle a type's lists. With no matching rule
  `scrud:collection` is used as before.
* Remove and reorder array items in edit mode, with validation errors shown
  next to the item and field they belong to. The operation travels with the
  one `PUT` its click triggers; one that cannot be applied cancels it with
  "This action is misconfigured." in the frame.
* Packaged, overridable UI layers: an installed app can ship components,
  stylesheets, CSS and JS items as package files, below every root branch and
  above the `scrud:*` built-ins. A branch overrides a layer item by name;
  deleting the override reverts to the packaged item. An override whose `base`
  differs from the installed layer item's ETag is a layer conflict, shown in
  the branch's effective items and reported by the new check
  `scrud_django_ui.W002` (a database check, a Warning, which also names a
  branch it could not check: a broken chain or a missing pinned snapshot); an
  invalid layer declaration or file is the check Error `scrud_django_ui.E002`,
  also logged at ERROR when the layers are read, and is left out. A file is
  invalid when its item's viewset would refuse it too: its JSON Schema, a
  missing field, a template that does not compile, a selector that does not
  parse. Layer
  items are not rows and are not in the item lists. Without a layer installed,
  `W002` costs one query per database unless an item is named with a layer
  prefix (an orphan of an uninstalled layer, which it still reports).
* Safe mode: `?ui-safe=1` (or the header `Scrud-UI-Safe: 1`) renders from
  packaged layers, built-ins and the default stylesheet only, ignoring every
  branch's stored items, and says so in a notice on the page. A safe page marks
  its frames and its `.scrud-branch-page` element with `data-scrud-safe="1"`,
  and `scrud-ui.js` sends the header on that page's own requests (a frame's
  `PUT`, the 412 reload, refreshes), so edits stay in safe mode. Safe mode is
  render-only: what an embedded view reads as data (a list of UI items, the
  studio's computed types) is the stored state. It reveals nothing new and
  changes no authorization.
* Computed, read-only resource types (`GET`, `HEAD` and `OPTIONS`; other
  methods 405): an app can register a type whose content Python computes per
  request, with a schema, JSON-LD, an ETag and rendering through the cascade.
  They are not listed in the service catalog. Authorization stays with scoped
  RBAC.
* Server-side embeds: a stored Jinja component (a node's, a list's or the
  page's) can embed another resource URL rendered on the server as the same
  user (RBAC, workflow and masking apply), in a given scope chain and view
  mode, with depth and per-response count limits, and cycles refused, as are
  a scope that is not a scope chain and a mode other than `"view"`. Without a
  `scope` (or with `none`), the embedded path's own `?ui-scope=` applies. An
  embedded view that raises is logged at ERROR (with `got_request_exception`
  sent) and runs in a savepoint, so a database error in it leaves the page's
  transaction usable. Because the signal is sent, Django's test `Client`
  (`raise_request_exception=True`, its default) re-raises that exception in a
  project's tests, as it does for a view that raises; the page itself shows
  "This embed failed.".
* JSON bodies from the browser for any method: `scrud-ui.js` can POST a
  collection (`data-scrud-json="form"`), send a fixed body
  (`data-scrud-json="fixed"`) and DELETE with JSON, keeping `If-Match`, the
  CSRF token, `Scrud-UI-Branch` and `Scrud-UI-Safe` (not a frame's scope or
  pointer). A write from inside a frame sends the frame's
  ETag as `If-Match` only when it goes to the frame's own URL; otherwise only
  the element's own `data-scrud-etag` (an empty one sends none).
* Studio additions in `scrud_django.ui.studio`: a live preview that renders
  unsaved drafts of items layered over a branch, marks the nodes a rule
  wins or loses, and runs in an opaque-origin sandbox (htmx's indicator
  rules come from a static file there, since its CSP allows no inline style
  without the nonce); and computed studio
  data, `ui-branch-items/<branch>/`, `ui-branch-status/<branch>/`,
  `ui-type-catalog/all/`, `ui-selectable-branches/mine/` and
  `ui-push-previews/<source>/?target=<name>` (what a push would change,
  without writing, and the studio's endpoints as the branch status has
  them), each listing only what the user may GET (a branch's
  status names a published ancestor above its published root only when the
  user may GET it). A packaged layer's items are public everywhere in the
  studio: the inspector's rules, the live preview's mark, the computed data,
  New component and the push preview's changes and conflicts read them with
  one check (`scrud_django.ui.branches.reads.may_read_item`); a packaged item
  is one with no stored row. Live-preview drafts are render-only too: an
  embedded list of the branch's items lists the stored item a draft
  replaces, and embedded studio data shows the stored items.
* The self-hosted studio, in `scrud_django.ui.studio`: a studio made of the
  UI itself, so that the studio can be edited with the studio. Its pages are
  the UI types' own resources rendered in the scope `studio`
  (`?ui-scope=studio`) by the app's packaged UI layer, `studio:`
  (`scrud_django.ui.studio.layer`): a branch's `ui-branches` detail at
  `?ui-scope=studio&ui-mode=view` is its workbench, a component, CSS or JS
  item its editor, a stylesheet its rule editor, a push its review, a branch
  version its page. The layer's page component `studio:page` is selected only
  in that scope. Every page links the layer's CSS item `studio:studio`, which
  selects only under `.studio` or `[data-studio…]`, and its JS items
  (`studio:studio`, `studio:rules`, `studio:inspector`, `studio:promote`,
  `studio:branch`, orders 0 to 4), which do nothing on a page without a
  workbench (on a push's page `studio:promote` only stops the `change` of
  its state input and its preview controls, and previews the target after
  the push). So the bodies of pages outside the studio render as
  before, but every HTML page of a site with the studio app installed, on
  every branch, links the layer's CSS item and its five JS items, unless the
  new setting `SCRUD_UI_STUDIO_LAYER` (default `True`; `studio_layer_enabled()`)
  is false (see Upgrading). It adds no rights: every write is an ordinary request to a
  resource view, and a control is shown only where the studio data offers
  its action. The setting `SCRUD_UI_STUDIO_BRANCH` (default `None`;
  `studio_branch()`) names the published root branch that hosts it, a tree of
  its own so that the app's CSS and JS don't load under the studio's prefix.
  See the "Self-hosted studio" chapter of the UI page.
* The workbench (`studio:workbench`): a branch picker in its top bar
  (`studio:branch-picker`, the embedded `ui-selectable-branches/mine/`: each
  branch the user may select, linked to its workbench when they may `GET`
  it), Items, Editor and Preview panes (Items
  and Editor collapse to rails, remembered per viewer in `localStorage`), the
  branch's items as a tree (`studio:items`: own, inherited and packaged
  items, the packaged ones in a collapsed "Packaged (N)" group per kind,
  conflicts, "Override on this branch"; the panes scroll on their own within
  a viewport-bounded row), a strip (`studio:status`:
  chain, counts, Pull, promote panels, pushes, history, the browse link) and
  a live preview in a sandboxed frame. The workbench's state (type, item,
  node, preview controls) is in the URL's query, so a link reproduces the
  view. A refused write shows the server's text in the workbench's notice.
* The editors: `studio:component-editor` and `studio:component-view`
  (`UIComponent`), `studio:text-editor` and `studio:text-view` (`UICss` and
  `UIJs`), selected in the scope `studio studio-editor`. An item opens in view
  mode when the branch is published or does not own it (an item with no URL
  shows its content as text, a Django-engine component is read-only). An own
  item's editor is its frame's form: Save is the frame's `PUT` with
  `If-Match` (a stale one gets the 412 reload), and the frame's Delete button
  deletes the branch's row, relabelled "Revert to inherited" when the branch
  then shows an ancestor's or a packaged item (the items entry's new
  `reverts_to`), else left "Delete" with a confirmation that nothing is
  inherited. Typing sends the editor's content to the live preview as a
  draft (300 ms after the last key; none on a published branch), and the
  drafts the preview leaves out are listed under the editor, as text.
* The rule editor: a stylesheet opens as its fields (`name` read-only,
  `applies_to`, `order` (its default, 0, as the placeholder when it is
  unset), `prefixes` as key/value rows, with one new prefix at
  a time) and its rules as rows of selector -> component inputs, each with
  Remove, Move up and Move down (they save at once) and an append row; every
  field is an input named by its JSON Pointer, saved only by Save, and a
  refused selector is shown beside its row (`studio:stylesheet-editor`,
  `studio:rules-editor`, `studio:rule-row`, `studio:field` and the view twins
  `studio:stylesheet-view`, `studio:rules-view`, `studio:rule-row-view`).
  Focus on a row marks its rule's matches in the live preview, with the
  stylesheet as the form shows it as a draft (the mark only on a published
  branch or in view mode), and shows "matches N nodes, wins on M" under the
  rows; leaving the rows clears the mark.
* The preview pane and the inspector: a type picker (`studio:type-picker`,
  the embedded `ui-type-catalog`) and mode, data context, scope, instance and
  pinned controls, each of which sets the URL state and submits the live
  preview again; and an inspector that explains the node clicked in the
  preview (from the preview's own window only) as text, with the preview's
  parameters and the exact pointer, and names the embedded resource a click
  inside one was in rather than explaining it, and explains the node again
  after a successful write from the workbench (a rule below the winner is
  shown as not tried). On a working branch it offers
  "Edit this component" and "New rule for this node" (the bootstrap studio's
  form, posted to `new-component` as JSON with the CSRF token; off while
  pinned).
* Publishing in the workbench. Promote: a "Promote to <target>…" panel for
  each entry of `actions.promote` (the parent, then the ancestors in the
  chain) loads the push preview (`studio:push-preview`, in the scope
  `studio studio-push`): the changes, each with its item before and after,
  the conflicts, and those on items the user can't read, counted. "Preview
  after push" shows the target with the branch pushed. Apply and Propose are
  the entry's own actions, above the review and kept in view while it
  scrolls; Apply stays off, with the reason, until the review
  has loaded and shows no conflict, readable or not. A push's page
  (`studio:push`, or `studio:push-view` for a user who may not `PUT` it)
  shows its source, target, state, label (a dash when it has none) and
  result, the preview of a push
  not yet applied with "Preview after push" (`studio:push-after`, when the
  studio's URLs are included: a type picker, and the target as it renders
  after the push in a sandboxed frame), and a state input (`proposed`, `applied`) saved only on
  Save, whose refusal (a workflow policy's, for example) is re-rendered with
  the server's message. History: the strip lists the branch's versions, each
  linked to its page in a new tab (`studio:version`: the ancestors' versions
  and the branch's own items then, as text), with "Restore to version N" when
  the user may `POST` that restore push (on published branches too). Branch
  settings: the branch itself embedded in the scope `studio studio-branch`
  (`studio:branch-form`, or `studio:branch-view`): label, description and
  base on a working branch, saved only on Save, the prefix as an input only
  for a user who may publish (in the scope `studio studio-branch
  studio-publish`), with "Remove the prefix" on a published branch, and the
  frame's Delete for a user who may delete the branch. "New branch" creates a
  branch (`name`, `parent` and `rbac_context`, defaulting to the
  workbench's) and links its workbench.
* Ways out when a change breaks the studio itself. With the studio app
  installed, the pages of the UI types and of the studio's computed types
  carry studio links (`<nav class="scrud-studio-links">`): to the studio
  root's workbench in view mode (when the setting names a branch with a
  prefix), to the same page in safe mode, and to the bootstrap studio. They
  are page chrome: a page component that leaves them out, or fails, is
  replaced by the built-in page. In safe mode the whole workbench renders
  from the layer, its panes included. The bootstrap studio is unchanged.
* The bootstrap studio reverts on published branches, so that it can undo a
  broken override on the studio root (the first of the ways out). `POST
  revert-item` accepts a published branch, `main` included: it is the
  `DELETE` of the branch's own row of the item through its resource view,
  with `If-Match` required and the API's checks and grants, no others. The
  strip lists a published branch's own items, and the editor shows them
  read-only with a revert control and no Save; an inherited item has none.
  The editor's item (`GET item`) gains `reverts_to`, as `ui-branch-items` has
  it, which labels the control "Revert to inherited", "Revert to packaged" or,
  with nothing readable beneath, "Delete from `<branch>`", which asks
  first. A revert answers an own row the user may not `GET` as a
  missing one (404), so that it reveals nothing. Every other
  studio write on a published branch (`save-item`, `new-component`, `pull`,
  `push`, drafts in a live preview) is still refused with
  `ui-studio-branch-read-only`.
* For the studio's components and scripts, and usable by any: stored Jinja
  components get `in_mount(href)` (an API URL mapped into the page's
  published prefix) and `api_url(slug, key=None)` (the API path of a
  registered type's list or detail; an unknown slug, or one whose route is
  not that type's resource view, fails the component)
  beside `embed`. The computed studio data gains *actions* (`{"method",
  "href", "body", "etag"}`, what a control sends unchanged, offered only when
  the user's grants allow it): each item of `ui-branch-items` has `override`
  (the `POST` that creates the branch's override of an item it shows but
  does not own) and `reverts_to`; `ui-branch-status` has `may_write`,
  `may_publish`, the latest 20 `pushes` and `versions` the user may read
  (each version with its `restore` action, or `null`), `actions` (`pull`, and
  `promote`: apply or propose a push to each ancestor) and the bootstrap
  studio's `endpoints` (`null` when its URLs are not included; with `sample`,
  a template with `{slug}`). On a published branch no write is offered but
  a restore. The live preview's bridge (`preview-bridge.js`) also posts
  `{"type": "scrud-preview:marks", "wins": M, "loses": L}` on load, after the
  errors message: the counts of the nodes marked as the marked rule winning
  and losing, read before the branch's scripts run (0 and 0 without a mark).
  The workbench's script exposes `window.ScrudStudio` for the layer's other
  scripts and a branch's overrides of them.

### Changed

* Links now reverse within the URL namespace the request was resolved under:
  `href`, `Location`, the schema and context `Link`s, the service URLs and the
  stored-policy URL of a workflow error. A DRF app that mounts scrud's routes
  under a namespaced `include()` gets namespaced links; before, those reverses
  only worked if the routes were also mounted globally. Without a namespace
  the links are as before.
* `services/` leaves out a registered type that no route of the serving
  URLconf names (another API's type, a UI type on a ninja API), where it
  answered 500 (`NoReverseMatch`). `ScrudServices.catalog` and `etag_for`
  leave it out too.
* A `ui-branches` write refused for its `prefix` (malformed, taken, or
  overlapping another branch's or the API's URLs) now has `name: "prefix"` in
  its 400 `ui-branch-invalid` problem, as a JSON Schema error names its field,
  so a refused PUT's HTML re-render shows the message beside the prefix.
* A requested view mode (`?ui-mode=view`, `Scrud-UI-Mode: view`, or an
  embed's `mode="view"`) also leaves out the frame's Delete button, even for
  a user who may DELETE the resource. A user in view mode because they may
  not PUT still gets it when they may DELETE.
* A UI item whose name starts with `scrud:` is refused with 400
  `ui-layer-name-reserved`.
* The built-in `array-edit` now shows Remove and Move controls in edit mode.
* In `scrud_django.ui`, writing a component or stylesheet is authorized by RBAC
  in the item's branch context instead of a global trusted role; on `main`
  (context `""`) the rules are the same as before. Viewing a branch means
  trusting everyone who can write to it: read the Security section.
* A JSON list of UI items that names a branch (`Scrud-UI-Branch` header or
  `ui-branch` parameter) it may not show answers 400 (`ui-branch-unavailable`).
* With `scrud_django.ui` installed, the lists of `ResourceViewSetGenericFilter`
  no longer read the UI's URL parameters (`ui-branch`, `ui-branch-confirm`,
  `ui-scope`, `ui-mode`, `ui-safe`) as content filters, which emptied them.
* The UI's `Vary` header adds `Scrud-UI-Mode`, `Scrud-UI-Branch`,
  `Scrud-UI-Safe` and `Cookie`. `scrud:page`
  gets a `css` list of the CSS file URLs; a custom page component should link
  them.
* Setting, changing or removing a branch's prefix (publishing it at site
  URLs), and deleting a published branch, need PUT on `ui-branches` in the
  context `""`. Setting or changing one refuses a prefix that overlaps
  another, hides the project's URLs or lies under the API's. A system check,
  `scrud_django_ui.W001` (a Warning), reports stored prefixes with those
  problems.
* Each change in a `ui-push-previews` response gains `changed`: the names of
  the fields the push changes in that row (JSON-LD term `UIPushChanged`). The
  self-hosted studio's push review marks those fields.

Behaviour for a site that creates no branch, and without the middleware, is
unchanged. The middleware costs one query per request outside the API's URLs.

### Fixed

* A frame's request made while its previous one is in flight (Move up
  clicked twice during a save of the rule editor, a change made during a
  save) was queued by htmx and dropped without a word when the save's answer
  replaced the frame. `scrud-ui.js` now refuses such a request and shows "Your
  change was not sent: an earlier save of this item was still in progress.
  Make the change again." in the frame that answers the save (follow-up
  `ui-inflight-edit-dropped`, reproduced in the self-hosted studio's
  acceptance run). A
  refused request that would have sent nothing new says nothing: Enter in a
  field, or typing and then a click on Save, fires the field's change and
  then the form's submit, and the change's save already carries the edit
  (array operations always count). A frame whose response handling throws
  (htmx's `htmx:onLoadError`) is no longer left refusing its requests.
* An embed in a studio preview requested in view mode (`preview` and
  `live-preview` with `mode` `view`, their default) renders in view mode, as
  with `mode="view"`: an embedded resource the user may `PUT` no longer shows
  its edit inputs and array operations there (the `embed-preview-mode`
  follow-up).
* On MySQL, a resource whose JSON content is larger than the server's
  `sort_buffer_size` (256 KB by default) no longer breaks the reads that
  sorted it (error 1038, "Out of sort memory"): UI rendering, CSS files, item
  lists, versions, pull, push, restore and branch deletion read such rows
  unsorted and sort them in Python, and the resource list's page is found
  among the keys alone, then read by key (one more query per list page, on
  MySQL only). See `mysql-sort-buffer` in the follow-ups for what remains.
* In the self-hosted studio, an applied push's page renders as a view, with
  no state form and no Delete button: the API refuses a PUT (400) and a
  DELETE (409) of an applied push, so the controls could only fail.
* The self-hosted studio's push review no longer marks a field changed when
  both sides are empty (null, "" and a missing key are equal). A real change,
  such as a row's `rbac_context` moving from main's "" to the target
  branch's context, stays marked.
* The rule editor's prefix rows wrap inside the Editor pane instead of
  running past it.
* The component editor's header reads "<engine> · mode: <mode>", the
  component's own `mode` field, instead of an unlabelled pair.
* The branch picker keeps the workbench state (type, item, instance, mode,
  context, scope and pointer, but not pinned) across a switch of branch. An
  item the new branch lacks shows an informational notice ("... is not on
  this branch.") instead of an empty editor.
* The self-hosted studio's workbench is bounded by the viewport, so the strip
  (Promote, Pushes, History) stays on the first screen with the editor open;
  the panes scroll inside it.

### Upgrading

* `json_resource_type` and `computed_resource_type` (with `compute`) now
  build a `TypeSpec`, which refuses (`ImproperlyConfigured`) what could never
  have worked: an empty or non-string slug or IRI, a slug or IRI of a
  built-in type (JSON Schema, JSON-LD, indexing and workflow policies) on a
  type that is not one. A hand-built `TypeSpec` (the ninja and neutral API;
  `computed_resource_type` takes none of these) also refuses a computed
  type's `checks`, `object_checks` or `content_filter`. `json_resource_type` also raises `TypeError` for a
  `schema_func`, `context_func` or `indexing_policy_func` that is not
  callable, when it is called rather than when the type registers. The
  slug's shape is not checked on DRF (a slug with a dot still registers);
  `scrud_django.ninja.api()` refuses one that is not a single URL segment of
  letters, digits, hyphens and underscores.
* A DRF view whose own `rbac_requirement()` returns an empty `access.AnyOf`,
  or one with an empty option, now raises (`ValueError`, a 500) instead of
  refusing or allowing every object.
* `ScrudException` and its subclasses are no longer DRF `APIException`s (they
  are neutral, `scrud_django.exceptions`). The DRF views wrap them
  (`scrud_django.exceptions.as_drf`), so the status and body of every answer
  are unchanged, including under an adopter's own `EXCEPTION_HANDLER`. That
  handler now receives a `scrud_django.exceptions.ScrudAPIException` for a
  scrud error, with the original on `.scrud`: one that branches on
  `isinstance(exc, WorkflowTransitionError)` (or any scrud class) must check
  `exc.scrud` instead (`scrud_exception_handler` accepts either). Code that
  catches `APIException` around a direct call into scrud-django must catch
  `ScrudException`. (The note under 0.12.0 that scrud errors are
  `APIException`s describes that release.)
* `scrud_django.reverse` is scrud-django's own function, no longer DRF's
  `rest_framework.reverse.reverse` re-exported. It has DRF's signature
  (`viewname, args=None, kwargs=None, request=None, format=None, **extra`)
  and gives the same URLs: through the request's DRF versioning scheme when
  it has one (`DEFAULT_VERSIONING_CLASS`), with the `?format=` override
  kept. Patching `rest_framework.reverse.reverse` no longer changes the URLs
  scrud-django builds (Link headers, a list envelope's `link`, the
  `services/` catalog).
* `ScrudAPIException`, the `APIException` that carries a scrud error through
  DRF, is defined once, at import, as `scrud_django.exceptions.ScrudAPIException`
  (`None` without DRF). `ScrudException.get_full_details()` answers as
  `APIException`'s did: `{"message": ..., "code": ...}`.
* Names moved into `scrud_django.core` stay importable from their old
  modules, as the same objects. The third-party and standard library names
  those modules happened to import are not re-exported.
* `WorkflowValidator` subclass overrides of `transition_for`, `authorize`,
  `allowed`, `allowed_on`, `authorize_without_policy` and
  `errors_hidden_unless_readable` no longer affect `__call__`, which runs the
  core's workflow check once.
* The internal view helpers `recheck_saved`, `cache_resource_type` and
  `check_every_context_of_policy` (on DELETE) are no longer called by the
  save and destroy paths, so overriding them no longer takes effect. Nor does
  an override of `write_checks` affect the post-save check or a DELETE's
  every-context check of a `WorkflowPolicy`: the core runs them in
  `authorizing_write(covered=self.checks_workflow(...))` itself. Overrides
  of `checks_workflow`, `check_post_save_permissions`, `object_for_checks`
  and `resource_type_iri_for` still take effect.
* On DRF, the workflow check's authorization now covers one save of one
  resource (`(type IRI, pk)`, none for a create), and that save consumes
  it. A grant conditioned on `scrud_workflow` now gets 403 for a view
  subclass that saves twice per validation, that calls `save_checked`
  without `instance=` on an update, whose `resource_type_iri_for`
  differs between the validation and the save, or that validates several
  resources before saving them (two serializers, a `many=True` create).

Behaviour without `scrud_django.ui` in `INSTALLED_APPS` is unchanged.
* Installing (or keeping) `scrud_django.ui.studio` now installs its packaged
  UI layer, `studio:`: every HTML page the UI renders, on every branch and
  outside the studio too, links the layer's CSS item `studio:studio` and
  its five JS items (immutable, privately cached files; the scripts do
  nothing without a workbench, the CSS selects only under `.studio` and
  `[data-studio…]`), and every item listing and branch's items include the
  layer's. To keep the bootstrap studio without the self-hosted one and
  without those files, turn the layer off in your settings:
  `SCRUD_UI_STUDIO_LAYER = False` (default `True`). Pages then link no
  `studio:` item and no item listing has one; the bootstrap studio, the
  studio's computed types and the studio links are unchanged. No config
  subclass is needed (see "Setting up the self-hosted studio" in the UI
  page).

## 0.15.0

This release fixes the workflow authorization and post-write notification
issues found in a design review of 0.14.0 (scrud-django#5 to #18). Some of
the fixes refuse writes and policies that 0.14.0 accepted, and change what
workflow actions receive and when they run: work through Upgrading before
you deploy it.

### Fixes

* A workflow write is authorized into the state its content is stored in,
  and a state no longer depends on the order of the policy's conditions.
  A resource's state was the first state (the initial states, then
  `states`, in the policy's order) whose condition its content met, but an
  update's new state was looked up only among the states a transition leads
  to from the stored one. Where state conditions overlap, an update could
  be authorized (and reported to `scrud_post_save` and workflow actions) as
  one transition while its content was stored in another state, one that
  no transition the writer may make leads to. And "the policy's order" was
  the database's: a stored policy lives in a JSON column, and PostgreSQL's
  `jsonb` and MySQL's JSON do not keep an object's keys in order, so the
  same content could be in different states on SQLite or MariaDB and on
  PostgreSQL or MySQL. Content is now in the one state whose condition it
  meets: every condition is evaluated, and content that meets more than
  one is ambiguous (the new
  `scrud_django.exceptions.WorkflowAmbiguousStateError`, a
  `WorkflowInvalidStateError`). An update's new state is its content's
  state, as for stored content, and a transition must lead there from the
  stored state. Under a policy whose conditions overlap, writes that were
  accepted before are refused (400, `workflow-transition-invalid`; the
  body names the states the content meets in `matching_states`, unless the
  error is hidden from a writer who may not read the policy or the
  resource):
  * a create or update whose body meets the conditions of more than one
    state, whichever of them a transition leads to;
  * an update of a resource whose stored content meets the conditions of
    more than one state (Upgrading).

  `scrud_post_save` reports such a write (one that skipped the
  `WorkflowValidator`) as `None` in `transitions`, with the error as
  `transition_error`, as an invalid transition. Policies whose state
  conditions do not overlap are unaffected. A create (or a move into a
  context) is in the state it is stored in: a policy may no longer name a
  state in both `initial_states` and `states` (below) (#5).

* A grant conditioned on `scrud_workflow` no longer authorizes a custom
  write action. Whether the operator allowed a request (leaving the
  transition to the workflow check) depended on its method alone, so any
  `scrud_workflow` grant for `http.POST`, even with `authorized_transitions:
  []`, authorized a POST `@action` of a `ResourceViewSet` subclass, whose
  write the workflow check never sees: the action ran and wrote, and its
  OPTIONS offered the POST. The operator now allows only the scrud
  viewset's `create` and `update` actions (DRF's `view.action`, which
  `ResourceViewMixin.checks_workflow` reads), and refuses every other
  action (403), a view that is not a viewset included. A role that should
  call such an action needs a grant for its method that is not conditioned
  on `scrud_workflow`; a subclass whose own action writes only through
  `create` or `update` (so the workflow check runs) may override
  `checks_workflow` to include it. The constant
  `scrud_django.mixins.view_mixins.WORKFLOW_METHODS` (the methods the
  operator allowed) is removed; `WORKFLOW_VIEW_ACTIONS` (action to method)
  replaces it.

* `restrict_update` is no longer bypassed by a transition whose lists lead
  from a restricted state to itself. A transition leads from every state of
  its `from` to every state of its `to`, and one leading from a state to
  itself was taken before `restrict_update` was asked, so its holders could
  edit the state in place: `republish: {from: [published, archived], to:
  published}` let them edit a `published` resource under `restrict_update:
  [published]`. A state in `restrict_update` is now updated in place only
  through a transition whose `from` and `to` each name that state alone
  (`{"from": "published", "to": "published"}`, or one-element lists); any
  other in-place update of it is refused (400, `workflow-transition-invalid`,
  "Update not allowed on this state"). The other pairs of such a transition,
  and self-loops of states not in `restrict_update`, are unchanged.
* Two transitions that lead from one state to another (the same pair, such
  as `publish: {from: [draft, archived], to: published}` and `republish:
  {from: archived, to: published}`) silently overwrote each other, the last
  one winning, so the grant a write needed depended on their order. Such a
  policy is now invalid (`ImproperlyConfigured` naming both transitions and
  the pair): a `WorkflowPolicy` POST or PUT is a 400
  (`workflow-policy-invalid`), a stored one is reported by `manage.py
  check --database` (`scrud_django.E005`) and a settings default by
  `manage.py check` (`scrud_django.E001`).
* A workflow write no longer reads every stored `WorkflowPolicy` of its
  type. The policy lookup (`scrud_django.workflow.stored_policies_for`)
  read all of a type's policies, in every context, and kept those of the
  checked context in Python, once per context a write is checked in, again
  for the `scrud_post_save` report and in a policy write's uniqueness
  check: with one policy per tenant, every write cost O(tenants). It now
  selects them in SQL by their `ResourceContext` rows, and the contexts a
  write is checked in are looked up in one query (new
  `stored_policies_in(resource_type, contexts)` and
  `workflow_policies_for(resource_type, contexts)`). So that a policy
  whose rows are stale (a `QuerySet.update()` or `bulk_create()` past
  `Resource.save()`) still governs its contexts, the query also selects
  policies by content: one without any row, one whose `rbac_context` is
  the checked context or a list, and, in the default context, one that
  names none. This reduces the policies returned, decoded and compiled to
  those of the checked contexts (and the stale ones); the database still
  evaluates the filter on every `WorkflowPolicy` row of the type, since
  the content fallbacks are OR'd into it.
* A workflow policy that names a state in both `initial_states` and
  `states` is invalid: the state had two conditions, a create reading one
  and an update the other. It is refused like the other invalid policies
  (`ImproperlyConfigured` naming the state): a `WorkflowPolicy` POST or PUT
  is a 400 (`workflow-policy-invalid`), a stored one is reported by
  `manage.py check --database` (`scrud_django.E005`) and a settings default
  by `manage.py check` (`scrud_django.E001`). A create's initial state is
  now the state it is stored in, when that is an initial state.
* The `WorkflowPolicy` JSON Schema no longer allows a transition to be a
  list of transition specifications, which no version of the compiler
  accepted: such a policy is still a 400, now refused by the schema
  (`json-invalid`) rather than by the policy check
  (`workflow-policy-invalid`).
* The new `scrud_django.W005` database check (`manage.py check --database
  <alias>`, and `migrate`) warns when a state condition of a settings
  default policy reads a top-level property that the JSON Schema of its
  type does not define. State conditions compile without type checking,
  so a misspelled property was accepted and made its state unreachable.
  `rbac_context` is always allowed; stored policies are not checked. It
  reports nothing for a type that is not registered on the database
  checked, or whose schema is not stored there; for a schema without a
  `properties` object, or one that may allow other properties
  (`additionalProperties` `true` or a schema; absent counts as `false`)
  or add some through `patternProperties`, `allOf`, `anyOf`, `oneOf`,
  `$ref`, `if`/`then`/`else`, `dependencies`, `dependentSchemas` or
  `unevaluatedProperties`; for a default that is invalid (E001 reports
  it); and on a database that is not migrated. The README's new "Workflow
  policies" section also says that a state condition reads `rbac_context`
  as stored (a list for a resource in several contexts), unlike a grant's
  condition, which reads the context being checked. A state condition
  that fails to evaluate (a property the content lacks) or gives no
  boolean is no match, as before, and is now logged at DEBUG on the
  `scrud_django.workflow` logger, naming the policy and the state. A
  failure of W005's type checker on a condition reports nothing for it,
  and is logged there at DEBUG with its traceback.
* A resource read from a read replica (a router whose `db_for_read` names
  another alias than its `db_for_write`) and then deleted ran its `on_delete`
  workflow action at once, on the replica's connection, before the delete
  committed and even if it rolled back. `scrud_post_save` and
  `scrud_post_delete` are now sent with `using` the database the write went
  to (`using`, else the router's `db_for_write`), and `ScrudSignalProcessor`
  registers the action there; without a `using` it asks the router, no
  longer the instance's `_state.db` (the database it was read from) first.
  Receivers that read `using` get that alias where they used to get `None`
  (#6).
* An `on_delete` workflow action (and any `scrud_post_delete` receiver)
  could not tell which resource was deleted: the signal is sent after
  Django's delete, which sets the instance's `pk` to `None`.
  `scrud_post_delete` now also sends `pk`, the deleted resource's primary
  key, taken before the delete; `instance` is unchanged (#7).
* `SCRUD_WORKFLOW_ACTIONS` entries are checked. A type's entry that is not
  a mapping made every write of the type a 500 (`TypeError` inside the
  write); it now runs no action, and is logged on the new
  `scrud_django.workflow_actions` logger. A misspelled key or type URI, or a
  value that is not callable (a dotted path), ran nothing, silently or with
  an anonymous log at commit. New system checks report them:
  `scrud_django.E007` (an entry that is not a mapping, or a setting that
  cannot be loaded), `E008` (a key other than `on_save` and `on_delete`),
  `E009` (a value neither callable nor `None`) and the database check
  `W006` (`check --database <alias>`: a type URI that is not a registered
  resource type). An action that raises is logged once, on
  `scrud_django.workflow_actions`, with its qualified name, the type URI,
  `on_save` or `on_delete` and the resource's pk; it is no longer logged by
  `transaction.on_commit` on `django.db.backends.base` (#10).
* A `Resource.objects` queryset's `delete()` (bulk deletes, and the admin's
  "delete selected") sent no `scrud_post_delete`, so no `on_delete` action
  ran for the resources it deleted. It now sends one per deleted resource,
  inside the delete, with `pk`, `using`, `resource_type_uri` and
  `action='DELETE'`, as `Resource.delete()` does, and the actions run when
  it commits. Should Django report more resources deleted than were
  signalled (the `post_delete` receiver `scrud_django.stamp_deletion`
  disconnected), the missing pks are logged as an error on
  `scrud_django.workflow_actions`. Raw saves (`loaddata`,
  django-reversion's revert), `QuerySet.update()`, `bulk_create()` and
  `bulk_update()` still send no scrud signal; this is now documented
  (README "Workflow actions") (#11).
* README "Workflow actions" now states how actions are delivered (at most
  once, synchronously after the commit and before the response, in write
  order per connection, with the live instance), what `transition_data`
  holds (`None` without a policy, `__SAME_STATE__`, `__INITIALIZE__`), how
  to get the requesting user (a middleware-set `ContextVar`), and shows a
  transactional outbox for events that must not be lost (#12).
* `scrud_post_save`'s `transition_data` lost information: a move into a
  context was reported as `__INITIALIZE__` without the state left, only the
  first context with a policy was reported, and `None` meant either "no
  policy applies" or "the transition is invalid" (a server-side write the
  workflow check did not see). `scrud_post_save` (and so every `on_save`
  action) now also sends `transitions`, a read-only mapping
  (`types.MappingProxyType`, the same one for every receiver) of each
  context the stored resource or the new content is in, where a policy
  applies, to the write's `TransitionData` there: the transition where the
  resource stays (`None` if invalid there), `__INITIALIZE__` where it
  enters, and the new reserved `__LEAVE__` (no proposed state; the prior
  state is the one it left) where it leaves; and `transition_error`, the
  workflow error that made `transition_data` `None`. `transition_data`
  itself changed as described under #5 (content that meets the conditions
  of more than one state is `None`, with the error) and the
  `restrict_update` fix (#9: an in-place update of a restricted state
  through a transition whose lists lead from it to itself is `None`, with
  the error, no longer that transition), and in two more cases: a create,
  or a move into the context, whose content is in no initial state is
  `None` with a `WorkflowInvalidInitialStateError` as `transition_error`
  (it was `TransitionData(None, None, "__INITIALIZE__")`, with no error),
  and is `None` in `transitions` there too; and a save whose row is not on
  the database written to (an instance copied with `save(using=...)`) is
  reported as a create instead of raising `AttributeError` (#15).
* A server-side save (the admin, `ResourceRegistration`, server code) of
  an invalid transition, one the workflow check would have refused, was
  saved silently: its `transition_data` was `None`, and nothing was
  logged. `Resource.save()` now logs each context where the save is
  invalid as a WARNING on the new `scrud_django.workflow` logger, once the
  row is written and before `scrud_post_save` is sent, naming the
  resource's pk, its type URI, the context, the policy and the error (and
  the states the content meets, when it meets several).
* `ScrudSignalProcessor` read `SCRUD_WORKFLOW_ACTIONS` once, when it was
  built, so `override_settings(SCRUD_WORKFLOW_ACTIONS=...)` did not change
  the actions the app ran. It now reads the setting on first use and again
  after it changes (`setting_changed`); a setting changed to one that
  cannot be loaded runs no action and is logged, never failing the write.
  Its receivers were connected weakly and without a `dispatch_uid`: a
  processor nobody kept was garbage-collected at once and did nothing, and
  a second one kept alive ran every action twice. They are now connected
  strongly under a fixed `dispatch_uid` per signal: building a processor
  replaces the one connected before (`connect()` connects one again). The
  class attribute `workflow_actions = {}`, shadowed by every instance, is
  now a property: a read-only view of the setting's actions, which every
  processor shares (`processor.workflow_actions[uri] = ...` raises
  `TypeError` rather than changing them for all), unless a mapping of the
  processor's own is assigned to it, which it returns as assigned;
  the dead `ScrudSignalProcessor()` in the test app's `ready()` is gone
  (#16).
* A resource type whose registration failed with a database error when the
  URLconf was imported (`json_resource_type` and the built-in types of
  `scrud_django.urls`) had no routes until the process restarted: a worker
  that started while the database was briefly unreachable answered 404 for
  those types, with only a warning ("expected for migrations") logged.
  The routes need no database, so they are now always returned, and the
  registration is retried when the type is next read (by a request or by
  `ResourceRegistration`): the process serves the type once the database is
  back. Until then, a request for the type fails with the retry's error (a
  500), not a 404. A retry inside a transaction that is rolled back is
  retried again. Two threads reading a pending type at once may each
  register it, as two processes starting at once may
  ([type-registration-race](follow-ups.md#type-registration-race)).
  `migrate`, `makemigrations` and `check` on a database not yet migrated
  still work.
* A process start rewrote every existing type's row: under `DEBUG` with a
  new ETag and modification time, otherwise as it was, each time with a
  django-reversion revision. A type whose row and documents are unchanged
  is now not written. Under `DEBUG`, a type whose row does change still
  gets a new ETag and modification time.
* A slug's "latest revision" (`get_resource_type_for`, where a slug has
  more than one row) was the greatest `revision` string, so `"9"` was read
  before `"10"`. It is now the highest number (a longer revision first,
  then the greater string, which orders revisions written as numbers
  without leading zeros numerically on every database), and rows of the
  same revision are read oldest first, so that every process reads the
  same one ([type-registration-race](follow-ups.md#type-registration-race))
  (#18). A process start updates that same row; it updated whichever row
  the database returned first, which reads might not use.
* The `W003`, `W004` and stored workflow policy (`E002`, `E003`, `E005`,
  `W001`) database checks passed silently when reading a migrated database
  failed, hiding a fault such as a missing grant. They now warn
  `scrud_django.W007`, naming the checks, the database and the error. The
  new `W005` and `W006` report such a failure with `W007` too, and so does
  `W006` when the URLconf cannot be imported. A database that is not
  migrated is still not checked, so that `migrate` runs, and neither is
  one that holds none of scrud_django's tables (a router's `allow_migrate`
  keeps them out), though Django records scrud_django's migrations as
  applied there.

### Upgrading

* A workflow policy in which two transitions cover the same (from, to) pair
  of states is now invalid. Run `manage.py check --database <alias>` for
  each database that stores `WorkflowPolicy` resources (and `manage.py
  check` for `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]`) before
  deploying, and give each pair one transition: a stored invalid
  policy fails every write of its type in its contexts closed
  (`ImproperlyConfigured`, a 500) until it is fixed or deleted, and an
  invalid default fails every write of its type.
* The workflow policy of a context is now found through the policies'
  `ResourceContext` rows, with the content as a fallback for stale rows
  (Fixes). The one case it misses is a policy whose `rbac_context` server
  code changed past `Resource.save()` (`QuerySet.update()`,
  `bulk_update()`) to a number, boolean or object (the default context)
  while its rows still name another context. If your code writes
  `WorkflowPolicy` resources that way, run `manage.py scrud_sync_contexts
  --check` (and without `--check` to repair) after deploying.
* A resource whose content meets the conditions of more than one state of
  its workflow policy can no longer be updated (400,
  `workflow-transition-invalid`) until the policy's conditions are made
  mutually exclusive (README "Workflow policies"), or its content is fixed
  by server code (`Resource.save()` past the API). Such content was stored
  before this release, or before a policy edit made the conditions
  overlap; it is not detected by any check. Before deploying, review your
  policies (stored `WorkflowPolicy` resources and
  `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]`) for conditions that can
  both hold, and give each state a condition that excludes the others'.
* A workflow policy that names a state in both `initial_states` and
  `states` is now invalid. Before deploying, run `manage.py check
  --database <alias>` for each database that stores `WorkflowPolicy`
  resources, and `manage.py check`, and give each such state one name and
  one condition: a stored invalid policy fails every write of its
  type in its contexts closed (`ImproperlyConfigured`, a 500) until it is
  fixed or deleted, and an invalid default every write of its type.
* An update in place of a state in `restrict_update` through a transition
  whose `from` or `to` lists other states as well is now refused. To keep
  allowing such edits, add a transition from that state to itself alone
  (`{"from": "published", "to": "published"}`) and grant it to the roles
  that should make them.
* A grant conditioned on `scrud_workflow` no longer authorizes a write
  other than a scrud viewset's `create` (POST to the list) and `update`
  (PUT to the detail route): a POST or PUT `@action` of a `ResourceViewSet`
  subclass, or a view of your own that is not a viewset, is now a 403 for a
  role holding only such a grant, and its OPTIONS no longer offers the
  method (#8). Give a role that should call such an action a grant for its
  method that is not conditioned on `scrud_workflow` (and check its writes
  in the action), or, for an action that writes only through `create` or
  `update` (so the workflow check runs), override
  `ResourceViewMixin.checks_workflow` to include it.
* Run `manage.py check --database <alias>` for each database alias: it
  also runs the checks that take no database (`scrud_django.E001` and
  `E007`-`E009` among them), while the database checks look only at the
  alias passed (`E002`, `E003`, `E005`, `W005`: the policies and types
  stored there), and `W006` only when that alias is the one `ResourceType`
  is written to (`router.db_for_write`). The new `E007`-`E009` errors fail
  `check` (and `runserver`, `migrate`) on a `SCRUD_WORKFLOW_ACTIONS` entry
  that never worked; fix or remove it. A
  `None` action is accepted (no action). Route the
  `scrud_django.workflow_actions` logger where you watch errors; a log
  filter or alert on `django.db.backends.base` for action failures no longer
  sees them.
* `on_delete` actions and `scrud_post_delete` receivers now also run for
  queryset and admin bulk deletes, once per deleted resource: make sure they
  can take a bulk delete's volume.
* A server-side save (`Resource.save()`: the admin,
  `ResourceRegistration`, your code) now reads the workflow policy of every
  context the stored resource and the new content are in, to report
  `transitions` (#15); it read only the first one's. Like an API write, it
  now fails closed (`ImproperlyConfigured`, before it writes) where any of
  those contexts has several stored `WorkflowPolicy` resources for its type,
  also a secondary context or one it moves the resource out of, or an
  invalid one. Before deploying, run `manage.py check --database <alias>`
  for each database that stores `WorkflowPolicy` resources, and delete all
  but one policy per type and context (`scrud_django.E002`) and fix or
  delete the invalid ones (`scrud_django.E005`).
* `scrud_post_save` sends two more keyword arguments, `transitions` and
  `transition_error`: an `on_save` action (or receiver) that names its
  keyword arguments must also take `**kwargs`.
* `scrud_django.workflow.TransitionData` is now immutable (a frozen
  dataclass; the same instance may reach several receivers): code that
  assigned to its `proposed_state`, `prior_state` or `transition` must build
  a new one (`dataclasses.replace`). The reserved transition names are the
  new constants `scrud_django.workflow.INITIALIZE`, `SAME_STATE` and
  `LEAVE`; a policy's refused reserved name (`__` prefix) now lists all
  three.
* `ScrudSignalProcessor.run_on_commit(action, sender, kwargs, kind)` takes
  the kind of action (`on_save` or `on_delete`, which a failure's log
  names) as a required fourth argument: a subclass that overrides or calls
  it must take or pass it.
* `ScrudSignalProcessor.workflow_actions` is now a read-only view of the
  `SCRUD_WORKFLOW_ACTIONS` setting's mapping, which every processor
  shares: a subclass that changed it in `__init__`
  (`self.workflow_actions[uri] = ...`) now gets a `TypeError`. Assign the
  processor a mapping of its own (`self.workflow_actions = {...}`), or put
  the actions in the setting.
* Route the new `scrud_django.workflow` logger where you watch warnings:
  it reports server-side saves (the admin, `ResourceRegistration`, your
  code) that are invalid under a workflow policy and were saved anyway.
* A `ScrudSignalProcessor` (or subclass) instance built in addition to the
  default one now replaces it rather than running alongside it: build it
  in the `ready()` of an app listed after `scrud_django`, and do not count
  on both running. The signals hold it: one built without keeping a
  reference now runs, until another is built.
* A resource type registration that fails with a database error at URLconf
  import is now logged by the `scrud_django.registration` logger (it was
  the root logger), naming the type, and `scrud_django.urls` no longer logs
  an error for it. It is a warning while the database is unreachable, not
  migrated, or its migration state cannot be read (a database error), and
  an error (no longer "expected") on a database that is reachable and
  migrated, where it is a fault, such as a missing grant, that fails every
  request for the type, or when its migration state cannot be told for
  another reason (a broken migration graph, of any app, which is logged
  with its traceback): alert on errors from that logger. `manage.py check`
  on a database that is not migrated reports a `scrudful.W001` warning for
  more routes (those of the types
  that could not be registered, which were missing before). They are
  warnings only (`migrate` runs), and are not reported once the database
  is migrated.

### Documentation

* `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]` gives fallbacks, not
  floors: a stored `WorkflowPolicy` for a type in a context replaces the
  default there, and may be looser. Writing one needs grants on the
  `WorkflowPolicy` type only, not on the type it governs, and it can rename
  or redefine the transitions that the context's `scrud_workflow` grants
  name. The behaviour is unchanged; the README ("Workflow policies") now
  says so
  ([policy-defaults-are-fallbacks](follow-ups.md#policy-defaults-are-fallbacks)).
  Treat writes of `WorkflowPolicy` as administrative grants (#17).

## 0.14.0

This release requires django-scoped-rbac 0.12.1 and scrudful 0.10.1
(Semantic HTTP 0.1 at spec commit `37ec1ce`), which are breaking: OPTIONS is
a 204 without content linking an HTTP Schema Resource (HSR), `Allow` lists
the methods the requester's grants allow, and a create's preconditions are
evaluated by scrudful. Work through Upgrading before you deploy it.

### Upgrading

1. URLs: include scrudful's HSR route once, in the root URLconf:
   `path("", include(scrudful.rest_framework.hsr_urls()))`. Without it every
   request of a scrud view raises `ImproperlyConfigured` (`manage.py check`
   reports `scrudful.E003`).
2. Settings: set `SCRUDFUL["BASE_URL"]` to the URL the API is served at.
   The HSR is built without a request; its schema and context links, and
   the HSR link each response carries, resolve against it. scrudful
   resolves only relative links against it: scrud's other response Links
   are absolute URLs built from the request, as before.
3. Migrate: django-scoped-rbac's `0008_collectionlock` adds the table of its
   collection lock (`scoped_rbac.CollectionLock`). A `GenericViewMixin`
   view's conditional create locks it on the view's `locked_write_database()`
   (the database its model is written to, below): run `migrate` there, and,
   with a database router, let its `allow_migrate` put `scoped_rbac`'s
   `CollectionLock` on that database. scoped-rbac's own `roles/` and
   `role-assignments/` lists (below) take that lock too, on the database
   their models are written to. `locked_write_database()` names the model
   by the view's `queryset` attribute, else its `serializer_class`
   attribute's `Meta.model`, else it is the default database (it runs
   before DRF wraps the request, so it calls no `get_queryset()`). A view
   whose model only `get_queryset()` names, written elsewhere, overrides
   it: once the request is authorized, the inherited one's transaction on
   another database than the one the router writes the model to is
   refused (`ImproperlyConfigured`) before any lock or write. So is one
   whose `get_queryset()` selects another database (`using()`), unless
   the view says how: a `get_queryset()` reading from a replica of the
   write database sets `reads_replica = True` on the view (new). That only
   lifts the refusal: inside the transaction the lookup, the list's
   validators and the locks read the write database whatever
   `get_queryset()` selects, so a list `ETag` a client got from the
   replica may lag behind, and a POST evaluated against it then gets a
   412. A view that selects its database by hand overrides
   `locked_write_database()` to return it, and must create there too (a
   `ModelSerializer` creates where the router writes); that is not
   checked. A replica view that sets neither gets `ImproperlyConfigured`
   on every PUT, PATCH, DELETE or conditional POST it is authorized for.
   (A `ResourceViewMixin` view has no `reads_replica`: its locked lookup
   reads the write database whatever its `get_queryset()` selects.)
4. Clients: an OPTIONS is a 204 without content or `Content-Type`; GET the
   document its HSR `Link`
   (`rel="https://w3id.org/semantic-http/ns#http-schema-resource-document"`)
   names for what the OPTIONS body held (`get`, `post`, ... with their
   schemas and `x-rdf-context`); it is the same for every requester.
   `Allow` lists the methods the requester's grants allow there (an
   anonymous user, or one without grants, may get `OPTIONS` alone). A
   list's POST is checked without a body, so it is listed when they may
   write in some context, whatever conditions their grants put on the body.
   A detail route's methods are checked against the stored resource, which
   the OPTIONS loads as the first method the requester may use somewhere
   loads it (GET, when they may read in some context): a resource that is
   missing, or that method may not reach, is a 404 (for a reader, as its
   GET is). A requester who may use no method there gets 204 with
   `Allow: OPTIONS` whether or not it exists. Every response of a scrud
   resource route but a CORS preflight carries the HSR link after its
   other Links; a list envelope's `link` is unchanged (the resource's schema
   and context). The collection schema and context documents
   (`collections-json-schema`, `collections-json-ld`) are plain DRF views:
   their OPTIONS is DRF's 200, with no HSR.
5. Clients of scoped-rbac's `roles/` and `role-assignments/` lists, which
   `scrud_django.urls` mounts: they now send `ETag` and `Last-Modified`, and
   a POST to them evaluates `If-Match`, `If-None-Match` and
   `If-Unmodified-Since` (412, 400), as scrud's own lists do.
6. Your code: a subclass of a scrud viewset that overrides a handler
   (`list`, `create`, ...) must be decorated with `@scrudful_viewset` again,
   so that scrudful handles the override, and an `@action` of one needs
   `@scrudful(...)` (`scrudful.E007` otherwise).
7. Your code: on a `GenericViewMixin` view, scrudful now evaluates a POST's
   preconditions against the list (as the requester would GET it) before
   your `create` runs, and when they need the list's validators the view
   holds scoped-rbac's collection lock of its model
   (`conditional_create_lock`) from after the request is authorized until
   the response. A `create` that scrudful serves need not call
   `list_precondition_response` or take a lock (calling it gives `None`:
   scrudful has evaluated). If your `create` took a lock of its own to
   serialize creates (the 0.13 pattern), move it into an override of
   `conditional_create_lock`: it must be held before the list is read,
   which is now before `create` runs.

   Every POST to the list (any POST but one to an item: `create`, an
   `@action(detail=False)` or the handler `@<action>.mapping.post` adds to
   one, or a POST handler of your own on a URL naming no item) carrying
   `If-Match`, `If-None-Match` or `If-Unmodified-Since` (but an
   `If-Match: *` without `If-None-Match`, which always passes on a list)
   now runs in one
   transaction, holding the lock when they need the list's validators,
   that an error response (4xx, 5xx) rolls back, and its preconditions
   must be evaluated. scrudful evaluates them before a scrudful handler
   with list validators runs (a viewset's `create`, which
   `scrudful_viewset` gives `Meta`'s, yours or scrud's), also when an
   undecorated handler of yours calls it. It evaluates nothing for a
   handler whose `@scrudful` has none (as for an `@action`, unless you
   pass it `list_etag_func=ScrudfulMeta.list_etag_func` and
   `list_last_modified_func=ScrudfulMeta.list_last_modified_func`), nor
   for a `create` such a handler calls (only the outer of two nested
   scrudful handlers evaluates; so also a viewset that a `@scrudful`
   function view calls), nor for a `create` override you did not decorate
   again with `@scrudful_viewset` that does not call `super().create()`.
   Call `list_precondition_response` first there, or in your `create`, as
   `ResourceViewMixin.create` does, and return the response it gives. A
   response that is no error (a success, a redirect) whose preconditions
   nothing evaluated, whether or not the handler wrote (a list action
   that searches too), raises `ImproperlyConfigured`, and what it wrote is
   rolled back. What an evaluation answers is your handler's to return: a
   handler that gets a 412 or 400 (from a scrudful handler it calls, or
   from `list_precondition_response`), or an exception an evaluation
   raised, must return it or let it propagate. One that drops it and
   answers otherwise may go undetected, and what it wrote then commits.
   A `dispatch` or `initial` of your own must call `super()`: a
   conditional create whose lock was not taken raises
   `ImproperlyConfigured` rather than run unserialized, whichever the list
   callbacks (yours too). A POST to an item is not covered: see
   Known issues. A handler of your own (no `@action`) routed with
   `as_view` on a collection nested under a parent whose URL keyword is
   the view's lookup keyword (`slug` for scrud's views:
   `parents/<slug>/notes/`) is taken for a POST to an item: pass
   `detail=False` to `as_view`, as a router does (a view that is no
   viewset: set `detail = False` on it), or make it an
   `@action(detail=False)`.
8. `manage.py check` warns `scrudful.W001` for the routes of a resource type
   whose HSR cannot be built, `json-schema-list` and `json-schema-detail`
   among scrud's own (Known issues). On a database not migrated yet
   `scrud_django.urls` registers no resource-type route, as before, so it
   warns nothing for them. A scrud view you route yourself (with `as_view`
   or a router) is still checked: its routes whose link callables read the
   resource type (one served by the viewset's `list`, and one served by
   `create`, `retrieve`, `update` or `destroy` with a
   `resource_type_name`) warn `scrudful.W001`; one served only by an
   `@action` whose `@scrudful` has no link callables does not. Migrate,
   then check.

### Changed

* OPTIONS, the HSR and `Allow` come from scrudful 0.10 (above). The body
  checks (an empty body, one nested too deep or holding a NUL, an
  `rbac_context` that cannot be stored) leave alone the body-less copies of
  an OPTIONS on which scrudful checks each method for `Allow`
  (`scoped_rbac.access.checks_allow`): without this every OPTIONS of a
  scrud route would be a 400 `body-missing`.
* A create's preconditions: scrudful 0.9 evaluates them before the view's
  `create` runs, against `Meta.list_etag_func` and
  `Meta.list_last_modified_func`, which for a POST give the list as the
  requester would GET it (`ListValidatorsMixin.create_list_validators`):
  the same 412, 400 and `conditional_list_too_large` 400 as before, the
  same problem details. The transaction of a POST to the list with
  preconditions to evaluate (any but an `If-Match: *` with no
  `If-None-Match`) now opens in `LockedWriteMixin.dispatch`. A conditional
  create (preconditions that need the list's validators) takes its lock
  (`conditional_create_lock`: the type's row for `ResourceViewMixin`, as
  before) in `initial`, after authentication, permissions and throttles,
  so scrudful evaluates under it. scrud records
  that scrudful evaluated them as it calls a handler's list callbacks
  (whichever its class or callbacks; `gate_uniform_errors` wraps them),
  which scrudful calls for a POST only to evaluate; whether they passed is
  not recorded. `ResourceViewMixin.create` evaluates them itself
  (`list_precondition_response`) when nothing has, so that a create called
  from an `@action` is evaluated too, and once.
* A locked write (PUT, PATCH, DELETE) rolls back on an error response
  (4xx, 5xx) only; a redirect (3xx) commits. It rolled back on any status
  outside 2xx, so a write answered with a redirect to what it wrote was
  lost. A conditional POST's transaction (above, new) follows the same
  rule.
* `GenericViewMixin` views' creates evaluate their preconditions (they
  evaluated none unless your `create` called `list_precondition_response`),
  and conditional ones run one at a time under scoped-rbac's
  `lock_collection` of the view's model.
* A request rewritten from an OPTIONS (middleware setting `request.method`,
  say from `X-HTTP-Method-Override`), which looks like scrudful's body-less
  copy of an OPTIONS, is refused (403, 401 for the anonymous) by
  `LockedWriteMixin.initial` too, whatever the order of a view's bases.

### Fixed

* `docs/follow-ups.md`, `scrudful-create-preconditions`: closed. scrudful
  evaluates a create's preconditions, and django-scoped-rbac 0.12 its own
  role and role-assignment lists'.
* Writes of resources (`ResourceViewMixin` views, `ResourceRegistration`)
  and the registration of resource types read the type, and the schema a
  body is validated against, on the type's write database (`type_db()`),
  not through the router's `db_for_read`, which a primary/replica router
  ignoring hints (as Django's documented example does) sends to a replica
  that may lag behind. The type's schema, context and indexing policy are
  read with it, on that database (`registration.TYPE_DOCUMENTS`). Through
  the router, in 0.13.0:
  - a create (conditional or not) and `ResourceRegistration.register` read
    their type;
  - a create and a PUT loaded the type's schema and context (as related
    objects): a body the current schema refuses could be validated against
    an older one, and stored;
  - `ResourceRegistration.delete`'s `scrud_post_delete` loaded the type
    again;
  - `ResourceTypeRegistration` (a type registered at startup) read the
    type, and the schema, context and indexing policy it compares with the
    files: a schema edited since was left in place, a type the replica did
    not have yet was stored again as a second row, and (outside `DEBUG`)
    the replica's copy of the type row was saved back;
  - after an API create or PUT (whose save check refreshes the saved
    resource, emptying its related objects), its type was loaded again by
    what read it later: the `Location`, and what runs on commit with it,
    the `SCRUD_WORKFLOW_ACTIONS` `ScrudSignalProcessor` defers and search
    indexing (which then indexed by the replica's indexing policy,
    or not at all where the replica lacked the type: the error is only
    logged);
  - a refused transition's link to its workflow policy loaded the policy's
    type (a 500 where the replica lacked it).

  A conditional create locks the type row it read: read through the router,
  two creates of a slug with several rows (which the registration above
  could store) could lock different rows, and not run one at a time.
  `GenericViewMixin.get_resource_type` still reads through the router: its
  type gives the view's links and the serializer's `resource_type` only.

### Known issues

* A POST `@action(detail=True)` that delegates to `update` (or writes the
  item itself) does not evaluate the item's `If-Match`: scrudful evaluates
  only the action's own `@scrudful`, and a POST takes no row lock
  (`docs/follow-ups.md`, `detail-post-action-preconditions`). Give the
  action's `@scrudful` the item's validators
  (`etag_func=ScrudfulMeta.etag_func`,
  `last_modified_func=ScrudfulMeta.last_modified_func`,
  `object_validators=True`): scrudful then loads the object first (its
  404 or 403 comes before any 412) and evaluates the POST against it
  (`If-None-Match: *` then fails). Or evaluate it in the action. Either
  way the row is not locked, so a concurrent write can still slip
  between.
* The HSR of a resource type with a schema and no JSON-LD context, such as
  `json-schema`, cannot be built: its GET is a 500 (`docs/follow-ups.md`,
  `hsr-context-less-types`). Its resources are served as before.

## 0.13.0

A grant's CEL condition that reads `rbac_context` now reads the context it
is evaluated in, in every check (scrud-django#2). This changes what existing
conditions on `rbac_context` allow, and a `has_context_permission` of your
own now only narrows what the grants allow on the detail route and after a
write: work through Upgrading before you deploy it.

### Upgrading

1. Roles: review grants whose CEL condition reads `rbac_context`. Each
   check now gives the condition the content with the context it is
   evaluated in as its `rbac_context`, where 0.12.1 gave it the value as
   written or stored: a list, or a value that is not a string (`null`, a
   number, an object), which stores the resource in the default context
   `""`. A resource without an `rbac_context` is read with `""` in `""`, so
   `rbac_context == ""` now holds for it there.
   * `rbac_context != "x"` now refuses a resource in `"x"` however it is
     stored, a write into `""` with an `rbac_context` that is not a string
     (under `!= ""`), and a workflow transition that moves a resource out
     of `"x"`. It is still no exclusion: a resource stored as `["x", "y"]`
     is readable, and may be updated (and moved out of `"x"` where no
     workflow policy applies there) or deleted, by a grant that holds in
     `"y"`, as access to a resource in several contexts needs any one of
     them. Keep a grant out of a context by assigning it in the contexts
     it covers (`RoleAssignment.rbac_context`).
   * `rbac_context == "a"` now holds for a resource stored as `["a", "b"]`
     where it is checked in `"a"`: such a grant in `"a"` can read, update
     and delete it, and move it out of `"b"` where no workflow policy
     applies there (removing a resource from a context needs no grant
     there, as before; a grant there conditioned on `scrud_workflow` still
     refuses it, `docs/follow-ups.md`, `workflow-grant-blocks-leaving`).
   * A condition written for a list now reads one context: `"a" in
     rbac_context` and `size(rbac_context) > 1` no longer hold as they did,
     and string functions such as `rbac_context.contains("a")` now match
     against that one context. Rewrite them to compare `rbac_context` with
     one context.
2. Your code: an operator function, and a `has_context_permission`,
   `has_object_permission` or `contexts_for` of your own, get the content
   as stored (or, in the workflow check, the body as sent), its
   `rbac_context` the whole value, as before. A `has_object_permission` of
   your own that asks `super()` reaches scoped-rbac's
   `has_context_permission`, whose CEL conditions read each context. A
   `has_context_permission` of your own, and its `super()` call, read the
   stored content, so on a view with one the scrud views now also ask the
   grants themselves, each context read as the resource is there, on the
   detail route and in the post-save check, as its list already did: such
   an override narrows what the grants allow, and one that allowed what the
   grants refuse no longer does. To have its `super()` call read each
   context too, pass it
   `scrud_django.permissions.condition_resource(obj, context)`.
3. Your code: a view of your own that composes scoped-rbac's
   `AccessControlledAPIView` with `ResourceViewMixin` or `GenericViewMixin`
   should put `scrud_django.mixins.view_mixins.ReadableMixin` first, as the
   scrud viewsets now do. Otherwise a refused write of a resource readable
   in one of its contexts is a 404, not a 403.

### Authorization

* Every check scrud-django runs gives a CEL condition the content as it is
  in each context, and an operator the content itself
  (`scrud_django.permissions.condition_resource`, a scoped-rbac
  `RequestResource`), as scoped-rbac's request check reads a list
  `rbac_context` since 0.11.2:
  * the object checks of a detail route and the post-save check, through
    the `has_context_permission` of each `IsAuthorized` that keeps
    scoped-rbac's (`reading_content`), and beside one with its own
    (`ListValidatorsMixin.check_grants_in_each_context`,
    `scrud_django.filters.grants_allow`);
  * whether a refused resource is a 404 or a 403: the scrud viewsets'
    `is_readable` is `object_readable` (`ReadableMixin`), whose grants check
    (`scrud_django.filters.readable_by_grants`) is scoped-rbac's
    `AccessControlledAPIView.is_readable` reading each context so;
  * the workflow check, in every context it checks, those an update moves
    the resource out of included;
  * lists, on both their SQL and per-object paths;
  * whether a workflow error names a stored policy or resource.
* Closed by this: a writer whose grant refuses `""` by a condition
  (`rbac_context != ""`) could write into `""` with an `rbac_context` that
  is not a string; a grant whose condition refuses `"x"` could read, list,
  overwrite and move a resource stored only in `"x"` as a list; and a
  writer under such a condition could move a resource out of `"x"` under
  `"x"`'s workflow policy.
* A context that a `contexts_for` of your own names and that is not one of
  the resource's leaves the object as it is (`docs/follow-ups.md`,
  `custom-contexts-conditions`).

## 0.12.1

This release requires django-scoped-rbac 0.11.2, which closes a way to write
a resource into a context a conditional grant refuses.

### Upgrading

1. Install django-scoped-rbac 0.11.2 or newer, below 0.12. The new floor
   comes with scrud-django 0.12.1; raise any pin of your own.
2. Clients: a POST or PUT whose `rbac_context` is a list holding an array or
   an object (`["a", ["b"]]`, `["a", {"@id": "x"}]`) now gets 400, for
   superusers too. Send a list of strings. scrud-django 0.12.0 stored such
   a resource in the default context `""`.
3. Roles: scoped-rbac's request check now reads each value of a list
   `rbac_context` on its own when it evaluates a condition on
   `rbac_context` (see Authorization). A create or update that a condition
   such as `rbac_context != "x"` let into `"x"` through a list is now a
   403. Resources already stored that way stay where they are, and such a
   grant can still read, overwrite and move them (see Known issues): look
   for resources whose `rbac_context` is a list that includes a context
   such a grant refuses.
4. Your code: a context that is not a `str`, such as a lazy string
   (`gettext_lazy`) or a number from a `contexts_for` of your own, now names
   no context. Only a grant in every context (`"*"`) reaches it. Return
   `str` contexts.

### Authorization

* The request check of a POST or PUT whose `rbac_context` is a list of
  strings checks each value as the object written there: the body with that
  value as its `rbac_context` (django-scoped-rbac #56). A condition that
  reads `rbac_context` reads one context at a time. In 0.12.0 it read the
  whole list, and a negated condition was true of it: a writer granted in
  every context but `"x"` (`rbac_context != "x"` in `"*"`) could store a
  resource in `"x"` by also naming another context. The workflow and
  post-save checks, the object checks and lists still give a condition the
  whole value (see Known issues).
* A list `rbac_context` holding an array or an object is refused with a 400
  problem (code `invalid`, an `errors` entry for `rbac_context`: "A context
  is a string, not an array or object."), before any grant is evaluated.
* Contexts are read as django-scoped-rbac 0.11.2 reads them
  (`access.context_name`): a `str` subclass by its characters, any other
  value as no context. Lists that a `contexts_for` of your own decides
  (`IsAuthorized` subclasses) read them so too, and agree with the detail
  route again. `rbac_contexts_of` gives exact `str`s, so a `StrEnum`
  member in content written from Python is stored and checked as its
  value.

### Packaging

* Releases are published to PyPI with trusted publishing from GitLab CI;
  no PyPI token is stored in the project.

### Known issues

* Outside scoped-rbac's request check, a grant condition that reads
  `rbac_context` reads the value as written or stored, not the context it
  is evaluated in (scrud-django#2; also in 0.12.0; fixed in 0.13.0). With
  a negated condition (`rbac_context != "x"`):
  * a writer still reaches `""` with an `rbac_context` that is not a string
    (`null`, a number, an object; a list holding a number, bool or null
    needs a grant in `"*"`);
  * a resource stored as a list naming `"x"` can be read, listed,
    overwritten and moved by that grant.

  In 0.12.1, keep such grants out of those contexts by context
  (`RoleAssignment.rbac_context`), not by a condition, or upgrade to 0.13.0.

## 0.12.0

This release moves scrud-django to Django 5.2, uv, scrudful 0.8 and
django-scoped-rbac 0.11. It has several breaking changes.

### Upgrading

Work through these in order: the first group before you deploy 0.12.0, the
second while you deploy it, then your roles, your code and your clients.
Each item points to the section below that has the details.

#### Before you deploy

1. Use Python 3.11 or newer and Django 5.2.
2. Dependencies: install `scrud-django[search]` if you use haystack search
   (django-haystack and Whoosh are no longer installed by default).
   scrud-django also no longer installs django-cors-headers,
   python-decouple, python-dotenv, rdflib or safetydance-test: declare
   those your project uses yourself (a project with `corsheaders` in
   `INSTALLED_APPS` otherwise fails to start). Raise any pins of your own
   below the new floors, or the install does not resolve:
   django-scoped-rbac 0.11.1 (below 0.12), scrudful 0.8 (below 0.9),
   djangorestframework 3.15, django-filter 25.1, django-reversion 5.1,
   jsonpath-ng 1.6 and fastjsonschema 2.19, and with the `search` extra
   django-haystack 3.3 and whoosh-reloaded 2.7.5 (see Requirements and
   packaging below).
3. Migrations of your own that import `django_jsonfield_backport.models.JSONField`
   must import `django.db.models.JSONField` instead, before you uninstall the
   backport.
4. `INSTALLED_APPS`: remove `django_jsonfield_backport`; make sure
   `django.contrib.auth`, `django.contrib.contenttypes`, `rest_framework`,
   `reversion`, `scoped_rbac` and `scrud_django` are listed, and `haystack` if
   you use search.
5. `REST_FRAMEWORK`: set `DEFAULT_PERMISSION_CLASSES` to
   `["scoped_rbac.permissions.IsAuthorized"]` and `EXCEPTION_HANDLER` to
   `scrud_django.exceptions.scrud_exception_handler` (see the README).
6. Search: if you use haystack, set `HAYSTACK_SIGNAL_PROCESSOR =
   "scrud_django.search.OnCommitSignalProcessor"`. Workflow actions
   (`SCRUD_WORKFLOW_ACTIONS`, a list or tuple; any other shape fails at
   startup) now run after the write commits; move one that must run inside
   the write, or veto it, to a `scrud_post_save` receiver (see Side effects
   on commit below).
7. Run your database at READ COMMITTED, the supported transaction isolation
   level (`manage.py check --database <alias>`, for the alias your router
   gives for `Resource` writes, reports another as `scrud_django.W002`). Give
   a file SQLite database that takes concurrent writes
   `"OPTIONS": {"transaction_mode": "IMMEDIATE"}`.
8. MySQL and MariaDB: use mysqlclient, InnoDB and a utf8mb4 database (MariaDB
   stores resource content as text in the database's character set) and
   connection, at READ COMMITTED (step 7). On MariaDB, clients must keep
   request bodies within 31 levels of nesting (see API changes below). A
   MySQL or MariaDB database migrated with a pre-release 0.12 build must be
   recreated: its context columns compare inexactly, and nothing detects it.
9. If you use `DATABASE_ROUTERS`, route `Resource`, `ResourceType`,
   `ResourceContext` and `ResourceRemoval` writes to one alias, and migrate
   them all there: `manage.py check` now reports a split as
   `scrud_django.E004`.

If you will load a dump of the 0.11 database into 0.12 (a backup, a
fixture), read item 15 first: a resource whose context is longer than 2048
bytes in UTF-8 must be given a shorter one in the 0.11 database before you
dump it, or the dump does not load.

#### Deploying

10. Stop every 0.11 process before you run `migrate`, and run none against
    the migrated database (no rolling deploy across this upgrade): 0.11 code
    does not keep `ResourceContext` rows, so a resource it moves stays listed
    in the context it left (to readers of that context), one it creates is
    listed to superusers only, and its deletes fail (a 500). If one did
    write, `manage.py scrud_sync_contexts --check` lists the resources whose
    rows disagree with their content (exit status 1), and
    `manage.py scrud_sync_contexts` re-syncs them (see Lists below).
    Run `manage.py migrate`. Migration `0008_resourcecontext` creates the
    `ResourceContext` table and fills it from every stored resource (one row
    per context; it reads every resource once, so plan for it on large
    tables). Lists are filtered by these rows: code that writes `Resource` rows
    with `QuerySet.update()`, `bulk_create()` or `bulk_update()` must save them
    with `save()` instead, or their lists go stale (see Lists below).
    Migration `0009_resourceremoval` creates the (empty) `ResourceRemoval`
    table, which records when a resource leaves a context, so that lists'
    `Last-Modified` moves on removals from then on;
    `0010_resource_base_manager` changes model options only (no SQL). Then
    run the database check of step 11. A resource stored with a context longer
    than 2048 bytes in UTF-8 gets no row for that context (see Lists below):
    the check reports it as `scrud_django.W003`; give it a shorter context or
    delete it.
11. Workflow policies: your stored `WorkflowPolicy` resources must be at most
    one per type and context, in one context each, and each must pass the
    checks a write now makes (transition names must not start with `__`;
    `restrict_update` must be a list). In this order:
    1. run `manage.py migrate` (step 10). While scrud_django's migrations are
       not all applied, the database check of stored policies reports
       nothing, so a plain `migrate` of a 0.11 database goes through;
    2. run `manage.py check --database <alias>`, for the alias your router
       gives for `Resource` writes. It reports the policies to fix as
       `scrud_django.E002`, `E003`, `E005` (errors) and `W001` (a warning);
    3. fix or delete each one it reports, through the API (a PUT checks a
       fixed policy) or `ResourceRegistration` (`delete`, `update`), and run
       the check again. Until then every write of the type in their contexts
       fails with `ImproperlyConfigured` (a 500), and later `migrate` runs on
       that database stop on the errors (`migrate --skip-checks` gets past
       them).

    Check your `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]` too
    (`manage.py check`, `scrud_django.E001`; give policies as mappings). A
    dotted-path function given there is now called once per process, so one
    whose result changes over time needs stored policies or a restart.
    State conditions now run on scoped-rbac's CEL engine, whose equality
    differs from `celpy`'s in a few cases (see Workflows below).

#### Roles and administration

12. Detail routes and lists now check each resource (see Authorization and
    Lists below). In 0.11 a user with a method on a type in any context could
    read, overwrite or delete every resource of the type. Now a GET needs
    `http.GET` on the type in one of the resource's contexts (a 404
    otherwise); a PUT or DELETE needs its method in one of them (refused, it
    is a 404, or a 403 if the user may read the resource), and a PUT needs
    it, after the save, in every context the resource ends up in (a 403, and
    nothing changes); a `WorkflowPolicy` resource's PUT or DELETE needs it in
    every context the policy is in. A list shows only what the requester may read: give users who
    list a type `http.GET` on the type itself, in each context whose
    resources they should see, as well as on its list type. Check your roles
    if they grant a method in one context and expect it to reach resources
    stored in another, or grant only the list type somewhere.
13. Roles: a grant conditioned on `scrud_workflow` now allows workflow
    transitions only (see Workflows below); it no longer gives `http.GET`
    (detail or list) or `http.DELETE`. Roles that should read need their own
    `http.GET` grant on the type, and roles that should delete their own
    `http.DELETE` grant. Check roles with an action of `"*"` conditioned on
    `scrud_workflow` in particular, and make each `authorized_transitions` a
    list of transition names.
14. Django admin: `Resource` and `ResourceType` are now shown to superusers
    only. Staff who are not superusers no longer see them, whatever model
    permissions they hold (a write there bypasses RBAC, the workflow and JSON
    Schema validation).
15. Backups and fixtures: `dumpdata` / `loaddata` of `scrud_django` round-trip,
    except that every loaded resource gets a new `ETag` and `Last-Modified`
    (as does a reversion revert; see Conditional requests below), so clients
    refetch it once after a restore.
    A dump may hold the `ResourceContext` rows or leave them out
    (`dumpdata scrud_django --exclude scrud_django.ResourceContext`, which
    makes it smaller); either way, loading rebuilds each resource's rows from
    its content, and a dumped row that disagrees with the content is dropped.
    A dump also loads into a database that already holds some of its
    resources (a staging copy, a partial restore): of two `ResourceRemoval`
    stamps of one type and context, the later is kept (loading one used to
    fail with `IntegrityError` there).
    On PostgreSQL, a fixture that lists `ResourceContext` rows before the
    resources they belong to, with rows that disagree with the content, can
    fail with `IntegrityError`: dump `Resource` first (`dumpdata scrud_django`
    does by default) or leave the context rows out of the dump.
    `loaddata` refuses (`ValueError`) a resource whose context is longer than
    2048 bytes in UTF-8 (see Lists below), so a 0.11 dump holding one does
    not load: before dumping, give such resources a shorter context (or
    delete them) in the 0.11 database, or migrate it first (`migrate` keeps
    them and `check --database` names them as `scrud_django.W003`), fix them
    there and dump that.
    A raw save of a `Resource` (`loaddata`, reversion's revert) must run inside
    a transaction: reversion's `Version.revert()` called outside
    `transaction.atomic()` now raises `TransactionManagementError` (wrap it, or
    use `Revision.revert()`, which is atomic).

#### Your code

16. Code: read "API changes" below for what is removed (the modules
    `scrud_django.decorators`, `settings`, `wsgi` and `asgi`,
    `utils.get_string_or_evaluate`, `ScrudServices`' validators,
    `WorkflowValidator.apply` and `permissions.TransitionCheck`), what `GenericViewMixin` subclasses must
    now provide, and the exception handler and error body changes. If you
    mount scrud-django's views without including `scrud_django.urls`, include
    `scoped_rbac.semantic_urls` once.
17. A PUT or DELETE now holds its row lock until its response is ready, on
    scrud's views and on your `GenericViewMixin` views alike (see Conditional
    requests below). Subclasses of `ResourceViewMixin` that override
    `dispatch`, `initial` or `get_queryset`, and `GenericViewMixin` subclasses
    that override `dispatch`, `get_object` or `filter_queryset`, must call
    `super()`; a `GenericViewMixin` view without a `queryset` attribute opens
    its write transaction on the default database unless it overrides
    `locked_write_database()`. A `GenericViewMixin` view locks the row with a
    query of its own (the model's base manager filtered by the URL's lookup;
    a `lookup_field` only the view's queryset has, an annotation, is first
    read as keys through that queryset), not through its queryset, so a
    queryset with `distinct()`, an annotation or a `select_related` of a
    nullable relation keeps working on PostgreSQL (which refuses
    `FOR UPDATE` on those). Server code that updates or deletes a resource
    should go through `ResourceRegistration.update` / `delete`, which lock it
    the same way. Server code that locks a `WorkflowPolicy` resource's row
    itself (`select_for_update()`) and then saves or deletes it must call
    `scrud_django.registration.lock_if_workflow_policy` in that transaction,
    on every database, before the `select_for_update()`, with the type read
    without the row lock:
    `lock_if_workflow_policy(get_resource_type_for("workflow-policies", using=db), db)`
    (both in `scrud_django.registration`; the README has the full example).
    Otherwise it deadlocks with an API write of the policy (see Workflows
    below).
18. `GenericViewMixin` lists: their `ETag` and `Last-Modified` now come from
    what the requester may list (see API changes below), so the view needs an
    `RbacFilter` among its `filter_backends` (`manage.py check` reports one
    without as `scrud_django.E006`, and its list is `ImproperlyConfigured`),
    and its `list` should serve `list_page()` (or `list_queryset()` without a
    paginator).
19. Your own `IsAuthorized` subclasses and operators on scrud views (see
    Authorization below) get plain data, as scoped-rbac's own checks give it
    (its issue #55 was closed by deciding not to guard checks). Every object
    check (the detail route's, the post-save check and a list's per-object
    check) gives their `has_object_permission`, `has_context_permission` and
    `contexts_for`, and your operators, the resource's content: the `dict`
    the `Resource` holds (`scrud_django.permissions.content_of`; `{}` for
    content that is not a JSON object), not the `Resource` (0.11 gave the
    instance). Read its fields (`obj.get("name")`); an override that read
    `obj.content`, `obj.pk` or `obj.rbac_contexts`, or tested
    `isinstance(obj, Resource)`, must change. scoped-rbac's default
    `contexts_for` reads the resource's contexts from that content on the
    scrud views: each check that gives a permission the content first gives
    every `IsAuthorized` whose class keeps the default
    `scrud_django.permissions.resource_contexts` as its `contexts_for`,
    whatever your `get_permissions` builds (an override of
    `check_object_permissions` that builds its own permissions bypasses that
    and gets a 500, failing closed). A `contexts_for` of your own gets the
    `dict`: call `resource_contexts(obj)` where you called
    `super().contexts_for(obj)`, which reads attributes a `dict` does not
    have (an `AttributeError`, a 500, failing closed). The request check of a
    POST or PUT gives the permission classes (their `has_permission` and
    `contexts_from`) and your operators the parsed body itself
    (`request.data`), and the workflow check gives their
    `has_context_permission` and your operators the body as sent: a check
    must only read what it gets (`body.get("owner")`, never
    `body.pop("owner")`), since one that changes it changes what is stored,
    a bug in that check which nothing guards. An operator that evaluates CEL
    itself passes the object it got (already plain `dict`s and `list`s). In
    the workflow check, read the transition with
    `scrud_django.permissions.current_transition()`, which replaces
    `TransitionCheck.transition`. They now also decide the post-save check
    (their `has_object_permission` and `has_context_permission` in every
    context), and they can refuse a workflow transition the policy allows,
    but not grant one it refuses (their `has_context_permission` is given
    the request body as sent in each context, not the stored resource). An
    object they refuse to read is a 404 on its detail route, for every
    method (it was a 403; see Authorization below).
    Your `GenericViewMixin` views' request check gives the parsed body the
    same way; their object checks give your model's instance, as
    scoped-rbac does, so an operator there that evaluates CEL itself passes
    the model's `to_cel()` (give the model one).
    `scoped_rbac.access.cel_mapping(None, obj)` reads it too, but an
    operator gets no request, so it leaves out the fields a model's
    `cel_resource(request)` gives the policy's CEL, and for a model without
    `to_cel()` it is `{}`: an operator written as a denial
    (`not cel.is_true(...)`) must refuse when the fields it reads are
    missing, or that undetermined result becomes an allow. Lists ask
    them too: on a view whose `IsAuthorized` subclass overrides
    `has_object_permission` or `has_context_permission`, a list keeps only
    the resources its `has_object_permission` allows (see Lists below), so
    it shows what the detail route shows; every resource of such a list then
    counts against `SCOPED_RBAC["CONDITIONAL_LIST_MAX_ROWS"]` (a 400 past
    it), and its `Last-Modified` no longer moves when a resource is removed
    (its `ETag` does). The same holds for your `GenericViewMixin` lists.
20. Code that reads a `ResourceType`'s `etag` or `modified_at` to see whether
    its resources changed must read a list's `ETag` and `Last-Modified`
    instead: writes of resources no longer change them (see API changes
    below).
21. Your resource types' JSON Schemas: a `$ref` may only point inside the
    schema (`#/...`). A type whose stored schema has another `$ref` (remote,
    `file:` or relative) refuses every write of its resources with 400 until
    the schema is changed, and JSON Schema `default` values are no longer
    applied (see API changes below).

#### Clients

22. Clients must send a JSON object as the body of a POST or PUT: form and
    multipart bodies get 415, and on the scrud resource views (and your
    views whose serializer uses `GenericSerializerMixin`) a JSON array or
    scalar, which 0.11 stored, gets 400, a validation error (scoped-rbac's
    `about:blank` problem with `code` `invalid`, or
    `{"non_field_errors": ["Expected a JSON object."]}`, or `["No data
    provided"]` for `null`, with uniform errors off). Give your own `GenericViewMixin` views
    `parser_classes = [RbacJSONParser]`.
23. Clients: a PUT or DELETE without `If-Match` or `If-Unmodified-Since`
    gets 428 (it got 400 with `{"missing-required-headers": [...]}`), and
    either header is now enough (both were required). ETags lost their
    version suffix, so every `ETag` a client kept from 0.11 is stale: its
    `If-Match` gets 412 and its `If-None-Match` a 200, so refetch first.
    `services/` sends no `Last-Modified` (revalidate it with
    `If-None-Match`), and OPTIONS bodies use scrudful's Semantic HTTP
    format (see Conditional requests below). An unauthenticated request
    gets 401, and a resource the client may not read is a 404 for every
    method (step 12; see Authorization below). The Role and RoleAssignment
    endpoints serve scoped-rbac 0.11's shapes (see API changes below).
24. Clients: workflow policies now apply in every context, not only `""`
    (see Workflows below). A create whose body is not a valid initial state
    under the policy of each context it names, or an update that is not a
    valid transition, or one the user may not make, in each context the
    resource is in, gets 400 (a ToDo
    with no `status` outside `""`, say); a body with `"rbac_context": ""` is
    checked as one without `rbac_context` (it skipped the default policy). A
    PUT that moves a resource into a context must be an initial state there,
    and the user's `http.PUT` grant there (not `http.POST`) must allow
    `__INITIALIZE__` if it is conditioned on `scrud_workflow`;
    `scrud_post_save` (and so workflow actions) reports such a move as
    `__INITIALIZE__`. A write that only a `scrud_workflow`-conditioned grant
    allows, in a context where no workflow policy applies, gets 403.
    Workflow error bodies changed: a stored policy is given as its URL in
    `policy` and `detail` (it was its content), and a settings default
    policy as `{"resource_type": ..., "default": true}`; `prior_state` and
    `proposed_state` are no longer swapped, and a create's `prior_state` is
    null; and the error is generic (`policy`, `prior_state` and
    `proposed_state` null) when the writer may not read the policy, or the
    stored resource. A refused `WorkflowPolicy` write's 400 is a
    `workflow-policy-invalid` problem whose `detail` says why.
25. Clients: on the scrud resource views, a body whose `rbac_context` is
    `[]` now gets 400 (it got 403), and lists of
    `ResourceViewSetGenericFilter` filter on their query parameters as JSON
    key lookups (see Lists below).
26. Clients: JSON Schema `default` values are not applied; send every value
    you want stored (and that a workflow state condition reads); a default
    no longer makes a body valid either. On the scrud resource views, a POST
    or PUT with an empty body, or with no `Content-Length` (a chunked body),
    gets 400 (`body-missing`), and one nested more than 100 levels deep
    (objects and arrays) gets 400 (`body-too-deep`), as does one with a NUL
    character (`\u0000`) in any string (`body-nul-character`). A DELETE of
    a resource a type uses as its schema, context or indexing policy gets
    409 (`resource-in-use`; it was a 500).
27. Clients: with `SCOPED_RBAC["UNIFORM_ERRORS"]` on (scoped-rbac's
    default), a 400 (malformed `If-Match` or `If-None-Match`), 412 or 428 is
    now problem details served as `application/problem+json` (it was
    `{"detail": ...}` as `application/json`; with uniform errors off it still
    is), and so is every other error that is not scrud-django's own, on
    every view `scrud_exception_handler` handles (step 5): for example a
    validation error's field messages become "This value is not valid." (see
    API changes below). A list envelope's `link` now spells the schema link
    `rel="describedby"` with `type="application/schema+json"`, as the `Link`
    header does (see Conditional requests below).
28. Clients: a POST to a list now evaluates `If-Match`,
    `If-Unmodified-Since` and `If-None-Match` against the list (see
    Conditional requests below). Drop `If-None-Match: *` from creates (it
    now always fails with 412, since the list exists), and send `If-Match`
    only with the list's current `ETag`. Schema and JSON-LD documents are
    now `application/schema+json` and `application/ld+json`; a client that
    requires `application/json` must send a plain `Accept: application/json`
    (or `?format=json`). DRF's content negotiation ignores q-values, so an
    `Accept` that also lists the `+json` type, at any weight, may get it.

### Lists

* A list's `page_count` is computed with the page size the request used
  (`?page_size`, at most 1000); it used the default of 100 whatever was
  asked.
* List endpoints are RBAC-filtered. A list shows exactly the resources the
  detail route shows the requester, as far as the view's `IsAuthorized`
  permissions (and subclasses of it) decide: those on which `http.GET` on the
  resource's type is allowed in **any** of the resource's usable contexts (not
  a reserved one), with a condition evaluated against the resource as the
  detail route's object check evaluates it (on the resource's content, a
  `dict`, which CEL reads and an operator gets; a grant that is only
  conditional lists the matching resources,
  while the detail route answers 403 until the user also holds an outright
  `http.GET` somewhere: scoped-rbac's request check refuses a grant it cannot
  decide without the object). The list type's `http.GET`
  (`https://api.openteams.com/json-schema/ResourceCollection?contents_type=...`)
  is still the check that opens the list (403 without it in any context); it
  no longer decides which resources are shown. Before, a user who could list a
  type saw every resource of it, in every context, stored `WorkflowPolicy`
  resources (CEL conditions included) among them.
* A resource with no usable context (`"rbac_context": []` stored server-side,
  or only reserved contexts) is listed, as it is read, by superusers only. A
  resource whose `rbac_context` is a reserved context (`"__x"`, `"*"`) is
  never listed, as its detail route is a 404 to everyone. (A context reserved
  only once normalised, such as `"\u200b__x"`, which only server code can
  store, can still be listed to superusers and to a user whose grant applies
  in every context, while its detail route is a 404, as in scoped-rbac.)
* Contexts match exactly, code point for code point, on every database, as
  on the detail route. MySQL's and MariaDB's default collations ignore case
  and accents, and their binary ones ignore trailing spaces, so there the
  `rbac_context` columns of `ResourceContext` and `ResourceRemoval` hold the
  context's UTF-8 bytes (`VARBINARY(2048)`): a list, and its
  `Last-Modified`, never take `"ACME"`, `"acmé"` or `"acme "` for `"acme"`,
  and a resource can be in contexts that differ only in case.
* Each resource's contexts are stored as `scrud_django.models.ResourceContext`
  rows, kept in step by `Resource.save()` (a new instance saved over an
  existing key included) and by raw saves (`loaddata`, reversion's revert,
  which must run inside a transaction), in the same transaction as the
  resource's row. A context longer than 2048 bytes in UTF-8 (so that its rows
  fit PostgreSQL's btree indexes; 683 characters of CJK are already over) is
  refused on every save path (`ValueError`). A resource stored before 0.12.0
  with a longer context is kept: migration `0008_resourcecontext` gives that
  context no row (it never truncates one), so lists leave the resource out
  there (superusers' lists excepted), its deletion stamps `__SOME_CONTEXT__`
  for it (superusers' lists), and saving its content fails with `ValueError`
  until it gets a shorter context. A new database check,
  `scrud_django.W003` (`manage.py check --database <alias>`, also run by
  `migrate`), names such resources. Lists find the resources of the contexts that
  grant `http.GET` outright in SQL; only the resources of contexts whose grant
  is conditional are checked one by one, at most
  `SCOPED_RBAC["CONDITIONAL_LIST_MAX_ROWS"]` of them (default 10 000; past it
  the list is a 400, `conditional_list_too_large`). Resources granted outright
  do not count. The cap counts the candidates before a
  `ResourceViewSetGenericFilter` list's query parameters narrow them, so such
  a list can be a 400 even when few resources match: counting after them
  would let the 400 tell how many resources the user cannot read match a
  filter. `QuerySet.update()`, `bulk_create()` and `bulk_update()` do not
  update the rows. A new management command, `manage.py
  scrud_sync_contexts [--check] [--database <alias>]`, compares every
  resource's rows with its content (it reads every resource) and re-syncs
  those that differ, each read again in its own transaction with the
  resource's row locked (so it can run while the API serves, and reports
  only drift that holds under the lock), stamping the contexts they left;
  `--check` changes nothing and exits with status 1 if any differ.
  Running it again changes nothing. A new database check,
  `scrud_django.W004` (`check --database`, also run by `migrate`), names the
  resources that have no row at all though their content names a context
  (written by a 0.11 process or `bulk_create()`); it cannot see a resource
  whose rows name a context it left (moved by `QuerySet.update()` or a 0.11
  process), which takes the command's full comparison.
* The filter is `scrud_django.filters.ResourceRbacFilter`, which
  `ResourceViewSet` and `ResourceViewSetGenericFilter` now set as their
  `filter_backends` (it is scoped-rbac's `RbacFilter` for detail lookups). A
  `ResourceViewMixin` view whose `filter_backends` holds no `RbacFilter` raises
  `ImproperlyConfigured` on its list instead of listing every resource.
  `ResourceViewMixin.list` now builds its page from
  `filter_queryset(get_queryset())`, so the view's filter backends run. A
  view whose `IsAuthorized` overrides `contexts_for` is listed per object
  with those contexts, each given the resource's content
  (`scrud_django.filters.filter_readable_resources_per_object`), so its list
  agrees with its detail route too.
* A view whose `IsAuthorized` (a subclass of your own) overrides
  `has_object_permission` or `has_context_permission` may refuse what the
  grants allow, which SQL cannot see. Its list is narrowed further, right
  after the RBAC filter (before query parameter filters): each resource is
  given to the permission class's `has_object_permission` as the detail
  route gives it (its content, a `dict`, with the request's `http.GET` on the
  item type; the view's `action` reads `"retrieve"` while it is asked), and
  only those it allows are listed, superusers' lists included. A
  `has_object_permission` that raises DRF's `PermissionDenied`,
  `NotAuthenticated` or `NotFound`, or Django's `Http404` or
  `PermissionDenied`, for a resource refuses that resource only, as on its
  detail route (`scrud_django.filters.REFUSALS`); any other exception
  fails the whole list. Every
  resource it examines counts against
  `SCOPED_RBAC["CONDITIONAL_LIST_MAX_ROWS"]`, outright-readable ones
  included (past it, the list is a 400 `conditional_list_too_large`). Its
  `ETag` and `Last-Modified` come from what it lists; a removal does not
  move its `Last-Modified` (the class may have refused the resource that
  left), its `ETag` changes
  ([list-last-modified-deletes](follow-ups.md#list-last-modified-deletes)).
  `GenericViewMixin` lists are narrowed the same way, each object given as
  it is. A permission class that overrides neither is listed in SQL as
  before. Only `IsAuthorized` permissions narrow a list: another
  `BasePermission` on the view (an owner check's `has_object_permission`,
  say) is not asked for lists, as in DRF, so its detail route refuses a
  resource that the list still shows, content included. Put such a rule in
  an `IsAuthorized` subclass, or apply it in a filter backend of the view
  (or its `get_queryset`), for the list to follow it.
* A list's `ETag` and `Last-Modified` come from what the requester gets: the
  `ETag` is a hash of the page's resources (their keys and ETags, in order),
  the list's count and the query parameters; `Last-Modified` is the newest
  `modified_at` of the resources the requester may list, or the newest time a
  resource left a context in which they may list every resource (deleted, or
  saved into other contexts: `scrud_django.models.ResourceRemoval`), whichever
  is later (none for an empty list with no such removal). A write to a
  resource they cannot read no longer changes them, so `If-None-Match` no
  longer tells when such a resource changes. They used to be the resource
  type's, which every write of the type changed. A removal from a context the
  requester reads only by a condition does not move `Last-Modified` (it could
  be of a resource they may not read), so use the `ETag` there
  ([list-last-modified-deletes](follow-ups.md#list-last-modified-deletes)).
* `ResourceViewSetGenericFilter` lists filter on their query parameters with
  JSON key lookups, which SQLite supports too (they used `content__contains`,
  which raised `NotSupportedError` there): `?key=value` keeps the resources
  whose content's top-level `key` is the string `value`; every value of a
  repeated parameter must match; a key is always a key, never a lookup
  (`?name__startswith=x` matches the key `"name__startswith"`); `page`,
  `page_size` and `format` are not filters (they used to be, so a paginated
  filtered list matched nothing); an integer key, or a NUL character in a key
  or value, is a 400.

### Requirements and packaging

* Python 3.11 or newer and Django 5.2 are required.
* Supported databases: SQLite, PostgreSQL, MySQL 8.4+ and MariaDB 11.4+, at
  READ COMMITTED (`scrud_django.W002` warns about another level). On MySQL
  and MariaDB use mysqlclient, InnoDB and a utf8mb4 database and connection;
  migrations `0008` and `0009` store contexts there as `VARBINARY(2048)`
  (see Lists). CI runs the suite on all four.
* Minimum versions of the other dependencies: djangorestframework 3.15,
  django-filter 25.1, django-reversion 5.1, jsonpath-ng 1.6 and
  fastjsonschema 2.19; with the `search` extra, django-haystack 3.3 and
  whoosh-reloaded 2.7.5 (the lowest versions the suite is run with).
* `django_jsonfield_backport` is no longer used. Remove it from `INSTALLED_APPS`.
  If your project has migrations of its own that import
  `django_jsonfield_backport.models.JSONField`, change those imports to
  `django.db.models.JSONField` before you uninstall the backport; otherwise
  those migrations no longer import.
* django-haystack and Whoosh are no longer installed by default; they are in
  the `search` extra (Whoosh as whoosh-reloaded). If `haystack` is in your
  `INSTALLED_APPS`, install `scrud-django[search]`.
* scrud-django no longer installs django-cors-headers, python-decouple,
  python-dotenv, rdflib or safetydance-test (0.11 did); declare
  them yourself if you use them.

### Conditional requests

Conditional request handling now comes from scrudful 0.8.

* A PUT or DELETE with no precondition returns 428 instead of 400. Either
  `If-Match` or `If-Unmodified-Since` is enough.
* ETags no longer carry a version suffix.
* A POST to a list evaluates its preconditions, as RFC 9110 requires,
  against the list's `ETag` and `Last-Modified` as the requester would GET
  them from that URL: `If-Match` (or else `If-Unmodified-Since`) that fails,
  and `If-None-Match: *` or the list's own `ETag`, are a 412, and a
  malformed `If-Match` or `If-None-Match` a 400, as on the detail routes,
  and nothing is created. They were ignored (scrudful evaluates none for a
  create;
  `scrudful-create-preconditions`, closed in 0.14.0).
  A POST without preconditions is unchanged. Computing the list's
  validators is a GET of the list: past
  `SCOPED_RBAC["CONDITIONAL_LIST_MAX_ROWS"]` such a POST is the same 400
  `conditional_list_too_large`, except with only `If-Match: *` (it creates,
  as an unconditional POST does) or `If-None-Match: *` (a 412), which need
  no validators. A POST whose preconditions need the validators evaluates
  them and creates in one transaction that first locks the type's
  `ResourceType` row (`FOR NO KEY UPDATE` on PostgreSQL, `FOR UPDATE` on
  MySQL and MariaDB; `scrud_django.registration.type_locked`), so two such
  POSTs with the same `If-Match` give one 201 and one 412. Other writes do
  not take that lock first (a MySQL or MariaDB write that inserts a row
  referring to the type may wait for it). A `create` of your own on
  `GenericViewMixin` should call `list_precondition_response(request)`
  first, and, to hold the list the same way, run it with `using=` and the
  create in such a transaction.
* Schema and JSON-LD documents are served as the media type their `Link`
  gives: a list's collection schema (`collections-json-schema/<slug>/`) and a
  JSON Schema resource (`json-schema/<id>/`) as `application/schema+json`, a
  list's collection context (`collections-json-ld/<slug>/`) and a JSON-LD
  context resource (`json-ld/<id>/`) as `application/ld+json` (on a GET,
  HEAD, or PUT of the resource), with `Vary: Accept`. They were
  `application/json`. A client that sends `Accept: application/json` (or
  `?format=json`) still gets the same body as `application/json`
  (`?format=schema-json` and `?format=ld-json` name the typed ones); lists,
  OPTIONS and errors keep their types. The collection context's content is unchanged
  ([collection-context-terms](follow-ups.md#collection-context-terms)).
* The service list's (`services/`) `ETag` is a hash of the catalog it
  serves, the same in every process and worker that registered the same
  services; it changes when the catalog does. It sends no `Last-Modified`.
  Both were the time the process last registered a service, so they changed
  at every process start and differed between workers (and `Last-Modified`
  was that time's local wall-clock time read in `TIME_ZONE`, hours off).
  `scrud_django.ScrudServices` loses `etag`, `last_modified`,
  `update_last_modified()`, `get_etag()` and `get_last_modified()`; use
  `etag_for(request)` and `catalog(request)`.
* The `Link` header now uses `rel="describedby"` with the type
  `application/schema+json`. A list envelope's `link` is now the same value
  as the resource's `Link` header (it used `rel="describedBy"` and
  `type="application/json"`).
* While `SCOPED_RBAC["UNIFORM_ERRORS"]` is on for DRF (scoped-rbac's
  default), scrudful's own 400 (a malformed `If-Match` or `If-None-Match`),
  412 (a failed precondition) and 428 (a missing one), which it answers
  before the view runs (on the resource views, your `GenericViewMixin`
  views and the service list, `services/`), are RFC 9457 problem details served as
  `application/problem+json` with the problem-details `Link`s, as
  scoped-rbac's own viewsets answer them: `type` `about:blank`, the reason
  phrase as `title`, `status`, scrudful's `detail` (a 428 also has
  `accepted-precondition-headers`) and a `code` (`malformed_precondition`,
  `precondition_failed`, `precondition_required`). They were
  `{"detail": ...}` as `application/json`. (The other errors that are not
  scrud-django's own, through `scrud_exception_handler`, are scoped-rbac's,
  with `about:blank` and a `code`, as these are.) With uniform errors off,
  they and those other errors keep their native bodies (`{"detail": ...}`,
  or field errors such as `{"non_field_errors": [...]}` for a body that is
  not a JSON object) as `application/json`, without the problem-details
  `Link`s, as scoped-rbac's own viewsets have it (the setting is read per
  request). scrud-django's own errors (the `body-missing`, `body-too-deep`,
  `body-nul-character`, `rbac-context-invalid`, `json-invalid`,
  `json-schema-invalid`, `resource-in-use` and workflow problems) are
  problem details whatever the setting, served as `application/problem+json`
  under the JSON renderer, with
  `https://api.openteams.com/http-problem/...` types
  (`http://api.openteams.com/http-problem/workflow-transition-invalid` for
  workflow transitions), no `code` and no problem-details `Link`s, as in
  0.11.
* OPTIONS bodies use scrudful's Semantic HTTP format, with `x-rdf-context`.
* A PUT or DELETE runs in one transaction on the database the router gives
  for `Resource` writes: the permission check, the lookup with the resource's
  row locked (`SELECT ... FOR UPDATE`), the object authorization, the
  `If-Match` / `If-Unmodified-Since` evaluation, the workflow check and the
  write of that same row. A concurrent write of the resource waits until the
  first commits, then evaluates its preconditions, authorization and workflow
  transition against what was committed: an `If-Match` the first write made
  stale is a 412 (a DELETE used to succeed and a PUT to overwrite the other
  write), and a transition the stored state no longer allows (for example
  `canceled` -> `done`) is refused with 400 (it used to commit). A response
  that is not a success rolls the whole request back. The lock is held until
  the response is ready, so concurrent writes of one resource now queue
  behind each other; a `WorkflowPolicy` write takes the `WorkflowPolicy` type
  lock before the row's, as before. The row is locked before the object check
  (so that the check reads the locked row): a user with `http.PUT` or
  `http.DELETE` on the type in some context can lock a row they may not read
  for the length of their request, which then answers 404 or 403. With
  `ATOMIC_REQUESTS = True` this transaction is a savepoint inside the
  request's, and a refused write still rolls back. SQLite ignores the row
  lock and lets one transaction write at a time: on a file database, a second
  concurrent writer fails with "database is locked" (a 500) rather than
  waiting. Give a file SQLite database that takes concurrent writes
  `"OPTIONS": {"transaction_mode": "IMMEDIATE"}` (Django 5.1 and later), so
  that the second writer waits and then gets its 412 or 400. A
  `GenericViewMixin` view (a model of your own) runs its PUT, PATCH and
  DELETE the same way, on the database the router gives for its
  `queryset`'s model, with the row the URL names locked before the lookup:
  two concurrent writes with the same `If-Match` used to both pass (a DELETE
  then a PUT even re-inserted the row).
* A delete outside the API (`Resource.delete()`, a `Resource` queryset's
  `delete()`, the admin's delete and "delete selected") locks the resource
  rows first, in primary key order, as the API's PUT and DELETE do, and so
  waits for a concurrent write of the same resource instead of deadlocking
  with it on PostgreSQL (`deadlock detected`, a 500 for the API request).
  The `WorkflowPolicy` type lock is `SELECT ... FOR NO KEY UPDATE` where the
  database has it (PostgreSQL), so that a policy deleted outside the API
  while an API write of it waits does not deadlock either. MySQL and MariaDB
  lack it and check a foreign key at once, so there a delete, a `save()` and
  a `scrud_sync_contexts` repair of a `WorkflowPolicy` take the type lock
  before the policy's row, as the API's writes do (on every database);
  otherwise one of them and an API write of the policy deadlocked
  (`Deadlock found`, a 500 for the API request). There a removal stamp is
  one `INSERT ... ON DUPLICATE KEY UPDATE`, so concurrent first removals from
  one context do not deadlock either.
* Every raw save of a resource (a reversion revert: `Version.revert()`,
  `Revision.revert()`, the admin's revert and recover; `loaddata` of a dump
  or backup) gives it a fresh `ETag` and `Last-Modified`. It kept the saved,
  older ones: a client revalidating with `If-Modified-Since` alone got 304
  for content that changed, and a list whose newest resource it was, or
  that it came back into after a deletion, could keep an older
  `Last-Modified`. Clients refetch each such resource (and its lists) once.
* READ COMMITTED is the supported transaction isolation level (PostgreSQL's
  default, and Django's for MySQL): a write that waited for a lock then sees
  what the write it waited for committed. A new database check,
  `scrud_django.W002` (`manage.py check --database <alias>`, also run by
  `migrate`), warns when transactions on the database scrud-django writes
  resources to run at any other level, READ UNCOMMITTED included (on MySQL
  and MariaDB it lets the workflow check read a policy whose write is later
  rolled back). On PostgreSQL, the second of two concurrent writes of one
  resource fails with a serialization error, a 500, instead of a 412 or 400,
  at REPEATABLE READ and SERIALIZABLE. At REPEATABLE READ, two POSTs to a
  list with the same `If-Match` can both create, and two `WorkflowPolicy`
  creates for one type and context can both be stored, with no error; at
  SERIALIZABLE the second of each fails with a serialization error (a 500)
  instead of a 412 or 400. On MySQL or MariaDB at REPEATABLE READ, the
  `WorkflowPolicy` uniqueness re-check can miss a concurrent duplicate
  ([policy-recheck-isolation](follow-ups.md#policy-recheck-isolation)).

### Authorization

* RBAC is enforced by scoped-rbac's `IsAuthorized` permission class. DRF's
  default permission is `AllowAny`, so a view without `IsAuthorized` is open to
  everyone, anonymous users included. `ResourceViewSet` and
  `ResourceViewSetGenericFilter` now set `permission_classes = [IsAuthorized]`
  themselves, so they fail closed whatever `DEFAULT_PERMISSION_CLASSES` says.
  Still set `"DEFAULT_PERMISSION_CLASSES": ["scoped_rbac.permissions.IsAuthorized"]`
  in `REST_FRAMEWORK` so that your other views fail closed too (see the README).
* Detail routes enforce object-level RBAC through scoped-rbac. An object the
  user cannot read now gives 404. A resource's `rbac_context` names its context
  only when it is a string or a list of strings. Resources with no
  `rbac_context`, or with any other value there (for example a JSON-LD context
  document's `{"@id": ...}` term definition), belong to the default context `""`.
* Whether the user can read a refused object (404 or 403 on its detail
  route, and whether a workflow error names its stored state) also asks the
  object checks of the view's `IsAuthorized` subclasses, as for a GET of the
  detail route whatever the request's method, as its list does: an object
  your `has_object_permission` or `has_context_permission` refuses to read
  is now a 404 for every method, as it is missing from the list (it was a
  403, which revealed that it exists). Object checks only narrow: one that
  allows what the grants refuse makes nothing readable. The same holds for
  `GenericViewMixin` views (`ListValidatorsMixin.object_readable`).
* Unauthenticated requests now get 401, through `scrud_exception_handler`
  (DRF's own handler answers 403 when the first authentication class, such
  as `SessionAuthentication`, sends no `WWW-Authenticate`).
* On the scrud resource views, a POST or PUT body whose `rbac_context` is
  an empty list gets 400
  (`https://api.openteams.com/http-problem/rbac-context-invalid`, "Invalid
  rbac_context"), and nothing is stored or changed. It used to get 403 from
  scoped-rbac's request check, superusers included. Leave `rbac_context` out,
  or give `""`, for the default context. Server code (`ResourceRegistration`)
  may still store `[]`: the resource is then in no context, and only
  superusers can read or list it. A context longer than 2048 bytes in UTF-8
  gets the same 400 through the API and a `ValueError` from
  `Resource.save()` (on PostgreSQL a longer multibyte context of 2048
  characters or fewer was a 500).
* Object checks give the permission class and the grants' conditions the
  stored resource's content, the `dict` the `Resource` holds, not a copy
  (`scrud_django.permissions.content_of`; `{}` for content that is not a
  JSON object). That is so on the detail route (GET, PUT and DELETE:
  `ResourceViewMixin.get_object` passes it to `check_object_permissions`,
  and so to `has_object_permission`, `has_context_permission`,
  `contexts_for` and the 404-or-403 readability check), in the post-save
  check and in a list's per-object check. A CEL condition reads the content
  (it raised `TypeError`, a 500, before), and an adopter's operator gets it
  as it gets the body on the request check: it got the `Resource` model
  instance, so an operator that reads the body (`resource.get("name")`)
  raised `AttributeError`, a 500, on every detail route and list its grant
  conditioned. (scoped-rbac's request check of a GET or DELETE still gives
  operators `None`: there is no body.) scoped-rbac's default `contexts_for`
  reads attributes, which a `dict` does not have: each of those checks
  first gives every `IsAuthorized` whose class keeps it (judged by its class,
  as scoped-rbac's `custom_contexts_for` judges it, so lists keep their SQL
  path) `scrud_django.permissions.resource_contexts`, which reads a
  resource's contexts from its content (`rbac_contexts_of`, as
  `Resource.rbac_contexts` does), whatever the view's `get_permissions()`
  returns. A resource stored
  in a context reserved once normalised is a 404 before the object check.
* Checks get plain data, as scoped-rbac's contract has it (its issue #55
  was closed by deciding not to guard them): scoped-rbac's request check of
  a POST or PUT gives the permission classes, their `contexts_from` and the
  grants' operators the parsed body itself (`request.data`), the workflow
  check gives them the body as sent (the serializer's `initial_data`, the
  same `dict`), and object checks the stored content. Each is an exact
  `dict` of plain JSON values, which CEL evaluates. Nested in the data an
  operator passes CEL (`{"resource": obj}`), a read-only view, or any
  mapping or sequence other than an exact `dict` or `list`, evaluates to an
  undetermined result, which an operator written as
  `not cel.is_true(expression, {"resource": obj})` turns into an allow.
  This holds on the `Resource` views; a `GenericViewMixin` view's object
  checks give operators your model's instance, as scoped-rbac does (see
  Upgrading). A check must only read what it gets (`obj.get("owner")`,
  never `obj.pop("owner")`): one that changes the body or the content
  changes what is stored (or what the response shows), which is a bug in
  that check, not something scrud-django guards against.
* Request bodies must be JSON. `ResourceViewSet` and
  `ResourceViewSetGenericFilter` set `parser_classes = [RbacJSONParser]`
  (`scoped_rbac.rest`): a form-encoded or multipart body gets 415, and a JSON
  body that is not an object (for example a list) gets 400. A form body could
  name `rbac_context` twice; scoped-rbac authorized the request by the last
  value while the resource was stored in both contexts. Give your own
  `GenericViewMixin` views the same `parser_classes`.
* A create or update is checked again after the save, before it commits: the
  request's method must be allowed in **every** context the stored resource is
  in, or the write is rolled back with 403. The check asks the view's
  permission classes, so an `IsAuthorized` subclass's overrides apply to it
  (it used to ask the policy directly): each `IsAuthorized`'s
  `has_object_permission` (as scoped-rbac's own post-save check asks it;
  superusers only for a resource in no usable context) and its
  `has_context_permission` in every context `contexts_for` names, both given
  the saved resource's content (a `dict`), as on the detail route.
* The workflow check asks the view's permission classes too: the request's
  policy must allow each transition, and then each `IsAuthorized`'s
  `has_context_permission(request, view, body, context)`, given the request
  body as sent (a `dict`) in that context, with the transition as
  `scrud_django.permissions.current_transition()`, must allow it as well
  (an override was not asked). An `IsAuthorized` subclass can therefore
  refuse a transition, never grant one the policy refuses: in this check
  `obj` is the request body as the writer sent it, not the stored
  resource, so a shortcut that trusts its fields (an owner, say) would be
  trusting the writer. A serializer used without a view asks the policy
  alone. A refusal is the workflow check's 400 (`workflow-transition-invalid`,
  "The user isn't authorized to perform this state transition"), before the
  save.
* The Django admin shows `Resource` and `ResourceType` to superusers only
  (`scrud_django.admin.SuperuserOnlyAdmin`): staff who are not superusers see
  neither, whatever model permissions they hold. A write in the admin
  bypasses scoped-rbac, the workflow and JSON Schema validation.
* A write is authorized in the contexts its body is stored in: a body whose
  `rbac_context` is absent, `null` or not a string (or a list of strings), for
  example a JSON-LD context document's `{"@id": ...}` term definition, is
  authorized in the default context `""`, where it is stored and read
  (`ResourceSerializer.contexts_from`, which `IsAuthorized` uses). A
  default-context writer used to get 403 for `"rbac_context": null` or a dict
  (scoped-rbac's default authorized that value as the context). A list with
  a member that is not a string is stored in `""` too, but is still refused:
  scoped-rbac's request check also needs the method in each member of a list.
* `"rbac_context": ""` now means the default context everywhere, exactly as
  leaving the key out does. Before, a body with `"rbac_context": ""` skipped the
  default workflow policy, so its initial-state check, transition validity and
  transition authorization did not apply.
* Workflow transitions are authorized in every context the resource is in
  **and** every context the write moves it to (see Workflows below). A user
  who may only make some transitions in one context can no longer make others
  by moving the resource into a context where they may write.
* Removing a resource from a context needs no grant in that context unless a
  workflow policy applies there. A PUT is authorized by the object check in
  any one context the stored resource is in, and after the save in every
  context it ends up in; a context it leaves is checked only under that
  context's workflow policy (the transition must be allowed there). So a user
  with `http.PUT` in `a` alone can PUT `"rbac_context": "a"` to a resource in
  `["a", "b"]`, and `b`'s readers lose it, as a DELETE grant in one context
  deletes a resource from all of them. A `WorkflowPolicy` resource is the
  exception: its update or delete needs the method in every context it is
  in.

### API changes

* A list's collection schema (`collections-json-schema/<slug>/`, its
  `describedby`) is now a valid JSON Schema that the list's body validates
  against. Its `content` was `{"properties": {"type": "array", ...}}`, which
  no validator compiles. It now types the body as an object and `content` as
  an array of envelope objects, types `next` and `previous` as a URL or
  `null`, describes each envelope's `link`, and no longer lists `first` and
  `last`, which a list never sends. The type's schema embedded as an
  envelope's `content` drops its `$id`, and its own `#` references point
  into the collection schema (they did not resolve). A type without a schema
  allows any content (`{}`; it was `{"type": "any"}`, not valid draft-04).
* Registering a resource type again, as every process start does, keeps its
  schema, JSON-LD context and indexing policy resources. Under `DEBUG`, which
  rewrites the type, each start stored new ones (a development database's
  `json-schema/` list grew with every `manage.py` command); now they are
  updated in place. Without `DEBUG`, unchanged ones are no longer rewritten,
  so their `ETag` and `Last-Modified` stay. Copies that `DEBUG` left behind
  are not referenced by any type; delete them through the API if you want.
* `scrud_django.ScrudServices` (`scrud_django.services`) loses `etag`,
  `last_modified`, `update_last_modified()`, `get_etag()` and
  `get_last_modified()`; use `etag_for(request)` and `catalog(request)` (see
  the `services/` bullet under Conditional requests).
* `scrud_django.decorators` is removed. Use `scrudful.rest_framework` instead.
* `scrud_django.settings`, `scrud_django.wsgi` and `scrud_django.asgi` are
  removed: the package no longer ships a Django project. Use your own project's
  settings, WSGI and ASGI modules.
* `scrud_django.utils.get_string_or_evaluate` is removed.
* `ResourceViewSet` and `ResourceViewSetGenericFilter` set
  `permission_classes = [IsAuthorized]`. A subclass that relied on a different
  `DEFAULT_PERMISSION_CLASSES` must set `permission_classes` itself.
* `scrud_django.urls` now also mounts scoped-rbac's semantic URLs at
  `semantic/`, which serve the schemas and JSON-LD contexts of scoped-rbac's
  own resources (Role, RoleAssignment and Policy), which the role endpoints'
  `Link` headers point to. A scrud resource type's schema and context are its
  `json-schema/<id>/` and `json-ld/<id>/` resources and its
  `collections-json-schema/<slug>/` and `collections-json-ld/<slug>/` views,
  as before. If you mount URLs yourself, include `scoped_rbac.semantic_urls`
  once.
* The Role and RoleAssignment endpoints that `scrud_django.urls` includes from
  `scoped_rbac.urls` now serve scoped-rbac 0.11's Role and RoleAssignment
  shapes. Clients of those endpoints must follow scoped-rbac 0.11.
* `GenericViewMixin` subclasses must provide the DRF `get_queryset()` and a
  lookup instead of `get_instance`, and put scoped-rbac's
  `AccessControlledAPIView` before `GenericAPIView` in their bases, so that
  `get_object()` is scoped and permission-checked.
* `scrud_exception_handler` keeps scrud-django's own error bodies and passes
  every other exception to scoped-rbac's problem details handler. Through it,
  non-scrud errors use scoped-rbac's uniform problem details project-wide, not
  only on scrud views: for example a DRF `ValidationError`'s field messages
  become "This value is not valid." and a 404 has a different body shape.
  scrud-django's own errors (`ScrudException` and subclasses) are
  `APIException`s whose `detail` is an `ErrorDetail` with a code, so they render
  as a 400 problem under DRF's own handler and scoped-rbac's handler too; only
  `scrud_exception_handler` sends their full body (`policy`, `prior_state`,
  `proposed_state`).
* `GenericSerializerMixin.to_internal_value` (and so `SerializerMixin`) answers
  400 for a body that is not a JSON object. This also applies to downstream
  serializers that use `GenericViewMixin`, and breaks bulk (list) creates
  through them.
* A write of a resource (`register`, `register_instance`, `update`, `delete`
  and the API's) no longer saves its resource type's row. It used to set the
  type's `etag` and `modified_at` to the write's (except on `update`, which
  saved another instance than the one it set them on) and save the whole row
  as the write had read it, so a copy read through a lagging replica, or
  before a re-registration of the type committed, wrote the old `schema`,
  `context` or `schema_uri` back. Nothing reads the type's `etag` and
  `modified_at` any more (lists compute their own validators, see Lists
  below), and the update locked the type's row until the write's
  transaction ended, so writes of one type queued behind each other. They
  now change only when the type is registered (`ResourceTypeRegistration`).
* `ResourceRegistration.update` and `delete` read the resource with its row
  locked and its type on the write database (`type_db()`), never through the
  router's `db_for_read` (a read replica could be stale), and write that
  instance (new `ResourceRegistration.update_locked` and `delete_locked`, for
  a row the caller read with `get_locked_resource` after
  `lock_if_workflow_policy`, in that order, in its transaction on
  `write_db()`). `get_resource_type_for(slug, using=None)` takes the database
  to read. `ResourceViewMixin` gains `dispatch`, `locked_write_db` and
  `locked()` (from the new `LockedWriteMixin`: the locked write of a PUT,
  PATCH or DELETE) and `initial` (the `WorkflowPolicy` type lock), and its
  `get_queryset` locks the rows it reads during one; its `update` and
  `destroy` no longer call `ResourceRegistration.update` / `delete`. A
  subclass that overrides `dispatch`, `initial` or `get_queryset` must call
  `super()`. The prior state `scrud_post_save` reports is read on the save's
  database (`ResourceMixin.get_transition_data(using)`).
* Database routing: `ResourceRegistration` saves a resource, its
  `ResourceContext` rows and its `ResourceRemoval` stamps on one database, the one
  its transaction is on (`write_db()`, `router.db_for_write(Resource)`, given
  the resource as the router's `instance` hint when there is one), and takes
  the `WorkflowPolicy` type lock there. It used to save the type row wherever
  the router sent `ResourceType` writes: with `Resource` and `ResourceType`
  routed to two aliases of one PostgreSQL database, a `WorkflowPolicy` write
  waited on its own lock forever (or until `lock_timeout`, a 500). A new system check, `scrud_django.E004` (run by
  `manage.py check`, no database needed), is an error when the router sends
  `Resource`, `ResourceType`, `ResourceContext` and `ResourceRemoval` writes
  to different aliases. Routing these models by instance hint is not supported: the API's
  writes open their transaction, and look the resource up, on the alias the
  router gives without a hint (there is no instance yet), so a resource a
  router places elsewhere by instance is a 404 to PUT and DELETE, and a POST
  that the router would save elsewhere fails. The check, which asks without a
  hint, cannot see such a router. (`ResourceRegistration.register_instance`
  passes the resource as the hint, so server code gets one transaction on the
  alias its save goes to.)
* `ResourceViewMixin.get_instance(request, slug)` now returns `get_object()`
  and ignores `slug`. scrudful reads the validators (ETag, Last-Modified) from
  the same object, so an override of `get_instance` no longer affects them.
* `GenericViewMixin` and `ResourceViewMixin` share three new bases in
  `scrud_django.mixins.view_mixins`: `ScrudfulMeta`, the `Meta` both read
  (validators, Links, problem-details errors, list validators; a fourth,
  `UniformErrorsMixin`, makes its `as_view` turn the class's scrudful
  handlers into `UniformErrorsViewFunc`s, whose problem-details errors apply
  only while uniform errors are on);
  `LockedWriteMixin` (`dispatch`, `locked_write_database()`, `locked()`,
  `locked_write_db`); and `ListValidatorsMixin` (`list_queryset()`,
  `list_page()`, `list_etag()`, `list_last_modified()`, and
  `filter_queryset()`, which runs the `filter_backends` itself to narrow a
  list by an overriding permission class's object check right after the
  `RbacFilter`, with `lists_by_object_checks()` and `object_for_checks()`;
  `scrud_django.filters.object_check_requirement` and
  `filter_by_object_checks` do the work). `GenericViewMixin`
  now runs a PUT, PATCH or DELETE in one transaction on
  `locked_write_database()` (`router.db_for_write` of its `queryset`'s model;
  the default database without a `queryset` attribute), its `get_object`
  locking the row the URL names first (`lock_object_row`, a query of its own,
  whatever the view's queryset; an annotated `lookup_field` is resolved to
  keys through the view's queryset first, and a lookup that then finds a row
  the lock did not take is a 404; `filter_queryset` only routes the lookup
  to that database), and gives its list the validators of
  `list_queryset()` (it gave the resource type's `etag` and `modified_at`,
  which a write of your model never changed, so a changed list could answer
  304). Its list needs an `RbacFilter` among its `filter_backends`
  (`ImproperlyConfigured` otherwise; the new system check
  `scrud_django.E006`, run by `manage.py check`, reports a `ResourceViewMixin`
  or `GenericViewMixin` viewset routed for `list` without one) and should
  serve `list_page()`. Its
  `Last-Modified` does not move on a deletion (no removal stamps for models of
  your own); its `ETag` does.
* `ResourceViewMixin.get_object` is DRF's lookup with the object check given
  the resource's content (`scrud_django.permissions.content_of`, see
  Authorization); it returns the `Resource`, whose `resource_type` is the
  view's. New `scrud_django.permissions.resource_contexts(obj)`: a
  resource's contexts from its content (a mapping), else scoped-rbac's
  `access.object_contexts(obj)`; the checks that give a permission the
  content give it to each `IsAuthorized` that keeps scoped-rbac's
  `contexts_for`, and a `contexts_for` of your own calls it in place of
  `super().contexts_for(obj)`.
  `ResourceViewMixin.get_resource_type()` (and `GenericViewMixin`'s) reads
  the type once per request and database and returns that instance after
  (`initial` forgets it): a request read it up to 20 times (measured by
  `tests/test_query_budget.py`, a list of a partner profile page now makes
  11 queries, a GET 8 and a PUT 25; they made 19, 14 and 43). `ResourceViewMixin.get_rbac_permissions()` gives the
  `IsAuthorized` permissions of the view (nested ones included), which
  `get_post_save_permissions()` returns and the `WorkflowValidator` asks.
  `check_post_save_permissions` calls each permission's
  `has_object_permission` unconditionally. `scrud_django.permissions.TransitionCheck`
  is removed (the workflow check gives the body as a `dict`). New
  `scrud_django.permissions.current_transition()`: the name of the
  transition the workflow check is authorizing while it asks the policy and
  the permission classes, `None` anywhere else (outside the workflow check,
  and where no workflow policy applies).
* New `scrud_django.models.ResourceRemoval` (migration
  `0009_resourceremoval`): one row per resource type and context, the last
  time a resource left that context. `Resource.save()` (raw saves included)
  stamps the contexts its content left, and a `post_delete` receiver every
  context of a deleted resource (`Model.delete()`, `ResourceRegistration`),
  in the write's transaction. `Resource.objects`, and the base manager
  (`Meta.base_manager_name`, migration `0010_resource_base_manager`, which
  Django's own bulk paths use), is a `ResourceQuerySet`, whose `delete()`
  stamps the contexts of all the resources it deletes on the database it
  deletes on (its `using()` alias, else the router's `db_for_write`, as
  Django's own `delete()`; not a read replica) once, by type then context,
  when it ends (so that two concurrent bulk deletes
  cannot deadlock on the stamps). Stamps are never pruned: there is one per
  type and context ever left, and removing one could make a list's
  `Last-Modified` go back, answering 304 for a list that lost a resource.
  `ResourceViewMixin.list_last_modified` reads them through
  `scrud_django.filters.readable_removal`. `QuerySet.update()` and the bulk
  methods stamp nothing, as they sync no context rows.
* `ResourceSerializer.update` (`serializer.save()` on an existing resource)
  writes through `ResourceRegistration.update_locked` in a transaction on
  `write_db(instance)` (the router's database for resource writes), after the
  `WorkflowPolicy` type lock; it read
  `instance.slug`, which a `Resource` does not have (`AttributeError`).
  `SerializerMixin.resource_type` falls back to `Meta.resource_type_slug`
  (it raised `TypeError` without a `resource_type` keyword).
* `scrud_django.__version__` is `"0+unknown"` when the package is imported
  from a source tree that is not installed (it raised `PackageNotFoundError`).
* `WorkflowValidator.apply`, `default_policies` and `cached_policies` are
  removed. A subclass that overrides `apply` is silently ignored. Default
  policies are built once in `scrud_django.conf`
  (`default_workflow_policies()`), and stored ones come from
  `scrud_django.workflow.workflow_policy_for`.
* `WorkflowTransitionError.policy` is a reference, never a policy's content:
  a `StoredPolicyReference` (a stored policy, given in the body as its URL),
  a `DefaultPolicyReference` (a settings default, given as
  `{"resource_type": "<type URI>", "default": true}`), or `None` in a generic
  error. `WorkflowPolicy` takes `default_for`, the type URI a settings
  default is for (`DefaultWorkflowPolicies` sets it; a `WorkflowPolicy`
  object given in the setting is kept as a copy per type, so
  `default_workflow_policy_for` no longer returns the configured object
  itself). `ResourceMixin.workflow_context_and_policy()` gives the context
  `get_workflow_policy`'s policy is for.
  `WorkflowValidator.transition_for` takes `entering`, and
  `ResourceSerializer` has a `contexts_from`.
* A JSON Schema's `$ref` may point only inside the schema (`#/...`). A remote,
  `file:` or relative `$ref` is refused with 400
  (`https://api.openteams.com/http-problem/json-schema-invalid`) when a JSON
  Schema is written, and a stored schema that does not compile fails closed:
  every write of its type is a 400 with a generic detail.
* JSON Schema `default` values are never applied. fastjsonschema filled them
  into the data it validated; JSON Schema validators are now compiled with
  `use_default=False`, so a body is validated, and stored, exactly as sent: a
  default can neither be stored nor make a body valid (for example through
  `if`/`then`). A default nested in an object the body gave used to be
  stored (the copy DRF validates shared it); a top-level one was dropped but
  seen by the workflow check, which now reads the body as sent (the
  serializer's `initial_data`), so it checks the contexts and the state the
  resource is stored with.
* On the scrud resource views (`ResourceViewMixin`; your
  `GenericViewMixin` views do not make these body checks), a POST or PUT
  whose body is empty, or has no `Content-Length` (a chunked body, which DRF
  does not read), gets 400
  (`https://api.openteams.com/http-problem/body-missing`, "Missing request
  body", `scrud_django.exceptions.RequestBodyMissingError`), before
  authorization; nothing is stored or changed. DRF read such a body as
  `{}`, so a POST created an empty resource and a PUT wiped the stored
  content. `{}` is still a body. A POST or PUT body nested more than
  `scrud_django.mixins.view_mixins.MAX_BODY_DEPTH` (100) levels deep,
  objects and arrays (`MARIADB_MAX_BODY_DEPTH`, 31, when resources are
  written to MariaDB, whose JSON column refuses a deeper document, a 500),
  gets 400
  (`https://api.openteams.com/http-problem/body-too-deep`, "Request body too
  deeply nested", `RequestBodyTooDeepError`), before authorization: code
  that walks a body recursively (reversion's serializer, an operator) failed
  on one a few hundred levels deep with `RecursionError`, a 500. A method the
  route does not serve still gets 405, whatever its body (too deep, an empty
  `rbac_context` list, a form body): its body is neither checked nor parsed.
* On the scrud resource views, a POST or PUT body with a NUL character
  (`\u0000`) in any string, a key or a value at any depth, gets 400
  (`https://api.openteams.com/http-problem/body-nul-character`, "NUL
  character in request body", `RequestBodyNulError`), before authorization,
  on every database. PostgreSQL's `jsonb` cannot hold one: such a POST was a
  500 there (`DataError`) and was stored on SQLite.
* A DELETE of a resource that a resource type uses as its JSON Schema, JSON-LD
  context or indexing policy gets 409 Conflict
  (`https://api.openteams.com/http-problem/resource-in-use`, "Resource in
  use", `scrud_django.exceptions.ResourceInUseError`), whose `used_by` lists
  each type URI and what it uses the resource as (`schema`, `context`,
  `indexing_policy`), and the resource is kept. It was a 500
  (`ProtectedError`). `ResourceRegistration.delete` and `Resource.delete()`
  still raise `ProtectedError`.
* The envelope's `last_modified` (and the search index's `modified_at`) no
  longer depend on `USE_TZ`. With `USE_TZ = False`, a stored modification time
  is naive and in `TIME_ZONE`; it used to be read as UTC, so the envelope
  disagreed with the `Last-Modified` header whenever `TIME_ZONE` was not UTC.
  Both now read it in `TIME_ZONE` (`scrud_django.utils.http_date_for`).

### Workflows

* Workflow policies now apply in every context, not only the default context
  `""`. The policy in effect for a resource type in a context is the stored
  `WorkflowPolicy` for that type whose `rbac_context` is that context (one that
  names no `rbac_context` is in `""`), else the type's default from
  `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]`. A policy stored in one context
  no longer affects any other. Before, writes outside `""` skipped the
  initial-state check, transition validity and transition authorization
  entirely, and storing any `WorkflowPolicy` for a type made every later write
  of that type fail with 500. Resources outside `""` whose bodies are not a
  valid initial state under the default policy (for example a ToDo with no
  `status`) are now refused with 400.
* A create must be a valid initial state under the policy of every context it
  names. An update must be a valid transition, and the user must be authorized
  for it (the `scrud_workflow` operator's `authorized_transitions`), under the
  policy of every context the resource is in. In a context the update moves it
  into (one the body names that it is not stored in), it is checked as a
  create: the body must be a valid initial state under that context's policy,
  and the user authorized for `__INITIALIZE__` there, by the request's
  method (`http.PUT`: a user who may only `http.POST` there cannot move a
  resource in, and an unconditional `http.PUT` grant there allows any move
  in of a resource in an initial state). So a resource cannot be carried into
  a context in a state nobody there could have created or moved it to (a
  "done" ToDo into a context where the writer may not "finish").
  `scrud_post_save`'s `transition_data` (which workflow actions read)
  reports such a move as `__INITIALIZE__` (no prior state) when the policy it
  reports under is that of an entered context.
* `scrud_django.workflow.workflow_policy_for(resource_type, context)` is the
  one policy lookup; the `WorkflowValidator` and
  `ResourceMixin.get_workflow_policy` (which picks the policy whose transition
  `scrud_post_save` reports) both use it.
* `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]` is validated once, by a system
  check (`scrud_django.E001`, run by `manage.py check`), and a default must pass
  the same transition and `restrict_update` checks as a stored policy. An
  invalid default makes only writes of its own type fail. A string
  `restrict_update` used to be read as a substring test; it is now an error (it
  must be a list of defined state names). Give each policy as its content (a
  mapping, for example `json.loads` of a file), not as a `WorkflowPolicy`: a
  function that builds `WorkflowPolicy` objects eagerly and raises on an invalid
  one makes the whole setting fail to load, so every type's default fails, not
  only that one
  ([eager-callable-default-policies](follow-ups.md#eager-callable-default-policies)).
  A dotted-path function given as the setting is now called once per process,
  not on every write: its result is cached until `SCRUD_WORKFLOW` changes
  (`setting_changed`, which `override_settings` sends). A function that returned
  different policies over time must be replaced by stored `WorkflowPolicy`
  resources or a restart.
* A workflow-conditioned grant (`scrud_workflow` operator) grants workflow
  transitions and nothing else (it fails closed). It allows the other checks
  of a POST or PUT on a scrud resource view that the workflow check covers
  (the request check, a PUT's object check, and the post-save check once the
  workflow check has authorized the write), and refuses everywhere else: a
  GET or HEAD (detail or list: the list leaves such resources out, as the
  detail route refuses them), a DELETE, a write the workflow check does not
  cover (your own views), and the readability that tells a 403 from a 404.
  It used to allow all of those, so a "may only cancel" role, whose grant
  of every action (`"*"`) on a type is conditioned on `scrud_workflow` with
  `"authorized_transitions": ["cancel"]`, read, listed and deleted every
  resource of the type in its context. Its `authorized_transitions` must be a
  list of transition names: a string (which was a substring test), a mapping
  (a key test) or a list holding anything but strings is an invalid
  condition, which refuses everywhere (a 403) and is logged at ERROR, once
  per value per process.
* A workflow-conditioned grant no longer allows a
  write in a context where no workflow policy applies: the write is refused
  with 403. Unconditional and CEL grants are unaffected. A CEL condition on a
  grant that authorizes a transition now reads the request body, as in
  scoped-rbac's request check. The workflow check passes operators (and the
  permission classes' `has_context_permission`) the request body as sent, a
  plain `dict`, as scoped-rbac's request check does, and the transition out
  of band: the `scrud_workflow` operator, and your permission classes, read
  it as `scrud_django.permissions.current_transition()` (its name while the
  workflow check authorizes it; `None` outside the workflow check and where
  no workflow policy applies). Your own operators read the body as in
  scoped-rbac's request check, and must not change it.
* A reserved transition name (one that starts with `__`) is refused, in stored
  policies and in defaults.
* Workflow error bodies give `prior_state` (the stored resource's state) and
  `proposed_state` (the body's) the right way round; an invalid transition
  used to swap them. A create has no prior state: its errors give
  `prior_state` null (it used to be the whole request body), and the
  `transition_data` that `scrud_post_save` sends for a create has
  `prior_state` `None` and `proposed_state` its initial state (it used to be
  `None` and the content).
* A `WorkflowPolicy` is checked when it is created or updated, and refused with
  400 (nothing is stored; `initial_states`, `states` and `transitions` that
  are not objects, and conditions that are not strings, are refused by the
  `WorkflowPolicy` schema and by `WorkflowPolicy` itself), a
  `https://api.openteams.com/http-problem/workflow-policy-invalid` problem
  ("Invalid workflow policy", `WorkflowPolicyInvalidError`, code
  `workflow_policy_invalid` under any exception handler) whose `detail` says
  why (for example which condition does not compile), when a state condition
  is not valid CEL, a transition is not an object with `from` and `to` naming
  defined states, a transition's name starts with `__` (reserved for
  `__INITIALIZE__` and `__SAME_STATE__`), `restrict_update` is not a list of
  defined state names, or `rbac_context` is present but not a string. (It
  used to be a field error, `{"workflow_policy": [...]}`, which scoped-rbac's
  problem details render as "This value is not valid.", without the reason.)
* There is at most one stored `WorkflowPolicy` per resource type and context. A
  create, or an update moving a policy into a context, that would make a second
  one is refused with 400 (not 409, the same `workflow-policy-invalid`
  problem), without naming the existing policy; update or delete the
  existing policy instead. `WorkflowPolicy` writes lock the
  `WorkflowPolicy` resource type's row (`select_for_update`, `FOR NO KEY
  UPDATE` on PostgreSQL) and check again
  after the save, so of two concurrent writes the second is refused. Every
  `WorkflowPolicy` write through `ResourceRegistration` (`register`,
  `register_instance`, `update`, `delete`, and the API's create, update and
  delete) takes that lock first, inside its transaction on the database
  the router gives for `Resource` writes (see "Database routing" under API
  changes), before it reads or writes the policy's row, so concurrent writes
  of one policy cannot deadlock. A write that saves a
  `Resource` directly (`save()`, bypassing `ResourceRegistration`) takes the
  lock before it writes the row too, but does not check uniqueness; code that
  locks a policy's row itself (`select_for_update()`) before saving or
  deleting it must call `scrud_django.registration.lock_if_workflow_policy`
  before that `select_for_update()` (Upgrading 17). If several
  were stored before (or past the API), none is picked: writes of the type in
  that context fail with `ImproperlyConfigured` until all but one are deleted.
  The database system check (`manage.py check --database <alias>`, for the
  alias your router gives for `Resource` writes, also run by `migrate`)
  reports them (`scrud_django.E002`; a policy whose list `rbac_context`
  names a context twice counts once there), policies whose
  `resource_type` is not a string (`scrud_django.E003`), policies that fail
  the checks a `WorkflowPolicy` write makes, or cannot be checked at all
  (`scrud_django.E005`: stored by an earlier version or server-side, through
  `ResourceRegistration`, which does not check them; every write of the type
  in their contexts fails with `ImproperlyConfigured`, a 500, naming the
  policy, until it is fixed or deleted), and policies stored with a list
  `rbac_context` (`scrud_django.W001`, a warning). A policy the check cannot
  even evaluate is reported as E005 too, rather than crashing the check.
  E002, E003 and E005 are errors: `check --database` fails on them, and so
  does `migrate` of a migrated database. On a database whose scrud_django
  migrations are not all applied (a 0.11 database before `migrate`) the
  check reports nothing, so that `migrate` can create the tables a fix
  needs: migrate, then run `check --database <alias>`, then fix or delete
  the policies it reports (through the API or `ResourceRegistration`;
  Upgrading step 11). The `WorkflowPolicy` schema now also declares
  `restrict_update` as an array of strings. These checks catch the policy
  errors known to make later writes fail; they do not prove that a policy
  which passes them is usable.
* A stored `WorkflowPolicy` is compiled once per version (its pk, ETag and
  `modified_at`), not on every write: `scrud_django.workflow.STORED_POLICY_CACHE`
  keeps up to `STORED_POLICY_CACHE_SIZE` (256) compiled policies per process,
  least recently used first out. The stored policies are still read on every
  write.
* A workflow error caused by a stored `WorkflowPolicy` now gives that policy's
  absolute URL in `policy` (and in `detail`, where the policy used to be)
  instead of its content. When the writer may not read that policy (no
  `http.GET` on `WorkflowPolicy` in its context), for example because it is
  another context's policy the resource is also in, the error is generic: the
  same status, `type` and `title`, a generic `message` and `detail`, and
  `policy`, `prior_state` and `proposed_state` null. An update's workflow
  error is generic in the same way when the writer may not read the stored
  resource (as the detail route decides it: `http.GET` in one of its
  contexts), for example a writer whose only grant is conditioned on
  `scrud_workflow`, so that it does not tell them the resource's stored
  state. A workflow error caused
  by a settings default policy names it by reference too, never by its
  content (its CEL conditions and every role's transitions used to be in
  `policy` and `detail`): `{"resource_type": "<type URI>", "default": true}`,
  the type the default is for, marked as the default. No workflow error body
  carries a policy's conditions or transitions.
* Updating or deleting a stored `WorkflowPolicy` needs `http.PUT` or
  `http.DELETE` on `WorkflowPolicy` in **every** context it applies to (403
  otherwise). The API now stores a policy in one context; this matters for a
  policy stored earlier with a list `rbac_context`.
* A `WorkflowPolicy` governs every resource of its type in its context, for
  every user there. Treat `http.POST`, `http.PUT` and `http.DELETE` on
  `http://api.openteams.com/json-ld/WorkflowPolicy` as an administrative grant.
* Workflow state conditions are evaluated with scoped-rbac's CEL engine,
  `scoped_rbac.cel`, instead of `celpy`. A condition that cannot be evaluated
  for a resource, for example because it reads a property the resource does not
  have, still counts as not matching.
* An invalid workflow state condition (one that does not compile) now raises
  `django.core.exceptions.ImproperlyConfigured` when the policy is loaded.
* CEL equality differs from `celpy` in a few cases. Equality between
  different numeric types and between unrelated types is now defined: `1 == 1.0`
  and `3 != "x"` are true where they used to be evaluation errors (which
  counted as not matching), while `true == 1` is false. Resource data that CEL
  cannot represent (a mapping that is not a `dict`, a tuple, a `Decimal`, or an
  integer of 2**64 or more) now makes the condition not match.

### Side effects on commit

* The `SCRUD_WORKFLOW_ACTIONS` of a resource's type (`on_save`, `on_delete`)
  now run when the write commits (`transaction.on_commit` on the write's
  database), not inside it: a write that is rolled back (the post-save check's
  403, a 412, any error) runs none of them. Outside a transaction they run at
  once, as before. An action that raises never fails the write or the
  response, inside a transaction or not (a server-side `save()` outside one
  used to raise the action's error): Django logs the error on the
  `django.db.backends.base` logger, so route that logger to see it. An action
  can no longer veto a write by raising, nor read the write's uncommitted
  state; do that in a `scrud_post_save` receiver. `OnCommitSignalProcessor`'s
  index errors are logged the same way.
* `SCRUD_WORKFLOW_ACTIONS` may be a tuple as well as a list (a tuple made
  every API write a 500). Any other shape (a string, a mapping, `None`), or
  a path to something other than a mapping, raises `ImproperlyConfigured`
  at startup.
* `scrud_post_save` and `scrud_post_delete` themselves still fire inside the
  write, before the post-save check, with the same arguments
  (`transition_data` included): a receiver may read or change the database in
  the write's transaction, and the post-save check sees what it did. A
  receiver whose work leaves the database (mail, queues, HTTP calls) should
  wrap it in `transaction.on_commit`.
* New `scrud_django.search.OnCommitSignalProcessor` for haystack: it updates
  the search index when the write commits, so a write rolled back with 403
  stays out of the index. haystack's `RealtimeSignalProcessor` indexes inside
  the write; set `HAYSTACK_SIGNAL_PROCESSOR` to the new processor (see the
  README).

### Known issues

On MariaDB a list's query-parameter filter ignores trailing spaces in the
value ([mariadb-content-filter-padding](follow-ups.md#mariadb-content-filter-padding)).
A POST to scoped-rbac's own Role and RoleAssignment lists ignores its
preconditions
(`scrudful-create-preconditions`, closed in 0.14.0).
Limitations kept by a decision are listed, with
the decision, under "Decided" in [follow-ups](follow-ups.md): the supported
isolation level
([policy-recheck-isolation](follow-ups.md#policy-recheck-isolation)), when
a removal moves a list's `Last-Modified`
([list-last-modified-deletes](follow-ups.md#list-last-modified-deletes)),
public type metadata
([public-type-metadata](follow-ups.md#public-type-metadata)), DELETE outside
the workflow
([delete-no-workflow-check](follow-ups.md#delete-no-workflow-check)), no cost
limit on administrators' conditions
([policy-grants-are-admin](follow-ups.md#policy-grants-are-admin)), callable
default policies
([eager-callable-default-policies](follow-ups.md#eager-callable-default-policies)),
the JSON Schema compiler's message in a 400
([schema-error-echoes-compiler-text](follow-ups.md#schema-error-echoes-compiler-text))
and the collection JSON-LD context's terms
([collection-context-terms](follow-ups.md#collection-context-terms)).
