# scrud-django

scrud-django is a Django library for building SCRUD (Search, Create, Read,
Update, Delete) REST APIs whose resources and resource types are stored as data
and described with JSON Schema and JSON-LD, served through django-ninja by
default (`scrud_django.urls`) or Django REST Framework (the `drf` extra,
`scrud_django.drf.urls`). It layers on django-scoped-rbac for
authorization. `README.md` covers usage; this file covers working in the repo.

## Upstream packages

django-scoped-rbac, scrudful, safetydance and safetydance-django are separate
projects installed from PyPI. Never edit them from here; if one has a bug, work
around it in this repo and record it in `docs/follow-ups.md`. Their docs and
source are in `.venv/lib/python3.13/site-packages/<pkg>/` (for example
`scoped_rbac`, `scrudful`, `safetydance`, `safetydance_django`).

- scrudful handles conditional requests (ETag, If-Match, 304/412/428).
- Object-level RBAC comes from scoped-rbac; detail routes authorize through
  `get_object()`. `ResourceViewSet` and `ResourceViewSetGenericFilter` set
  `permission_classes = [IsAuthorized]` themselves so they fail closed even
  under DRF's `AllowAny` default; keep it that way (`tests/test_authz.py`).
- The combined exception handler is `scrud_django.drf.exceptions.scrud_exception_handler`.

## Architecture

Domain logic (authorization requirements, workflow checks, bodies, URLs, list
queries, writes, reads) lives in `scrud_django/core/`, which is framework
neutral: it takes a plain Django request and imports nothing from
`rest_framework`, `django_filters`, `scrudful.rest_framework` or scoped-rbac's
DRF modules (`tests/test_core_imports.py` holds the deny list). It does import
`scrud_django.exceptions`, which loads `rest_framework.exceptions` when DRF is
installed (a scrud error's detail is then DRF's `ErrorDetail`), and works
without it. Two front ends adapt it: django-ninja, the default
(`scrud_django.urls` is `scrud_django.ninja.api(types=[])` in the URL
namespace `scrud`, plus `scoped_rbac.semantic_urls`; the `checks.py`
checks `scrud_django.E010` and `E011` report two scrud APIs in one
namespace (or a version's namespace included twice in one), and DRF
registrations beside the ninja `scrud_django.urls`; `E014`-`E019` report
API versions served wrongly (below);
`W008` and `W009`, a routed scrud ninja API beside `REST_FRAMEWORK`
throttles or authentication classes it does not read, and without
`SCRUDFUL["BASE_URL"]`), and
DRF, the `drf` extra (`scrud_django.drf.urls`, which `tests/urls.py`
includes so that the DRF suites test DRF). The DRF views and mixins are
adapters (the `scrud_django.drf` package; the old paths
`scrud_django.views`, `.filters`, `.permissions`, ... are deprecated
aliases, `scrud_django/_aliases.py`, and scrud's own code and tests import
the new paths: `pyproject.toml`'s `filterwarnings` makes an alias's warning
an error): they delegate to `core` for the pieces they call (requirements
and grants, the workflow check, body checks, list queries and validators,
the save and post-save checks, URLs) and map its `ScrudException`s and
access errors to DRF's
(`drf.exceptions.as_drf`, `drf_error`). The facade in `core/resources.py`
(`check_request`, `load_for_read`, `object_readable`, `readable_content`,
`allowed_methods`, `check_object`, `readable_queryset`, `validate_write`,
`create`, `update`, `destroy`) is not called by DRF (which calls the
unguarded `_readable_content` and `found_item`); the ninja adapter calls it,
and the `tests/test_core_*` modules (`tests/test_core_parity.py` against the
DRF routes) and `tests/test_front_end_parity.py` pin it.
`readable_queryset` (of a GET or HEAD), `load_for_read` and
`validate_write` ask the route's request check (`check_request`: for a
list's GET each grants leaf as its list type, else each leaf's
`has_permission`, with the body for a write) before anything is looked up,
as DRF's `initial()` does. Its functions that decide access by a
requirement (`check_request`, `load_for_read`, `object_readable`,
`readable_content`, `allowed_methods`, `check_object`, `readable_queryset`,
`validate_write`, `create`, `update`, `destroy` without a `check`,
`list_last_modified`, and `core.writes`' `save_checked` without a
`recheck`) take it through `core.requirements.Requirement.of` (a frozen
`Requirement`, whose `AnyOf` is the core's own, scoped-rbac's converted),
which refuses one that asks no grants (`ImproperlyConfigured`), an `AnyOf`
with an option of hooks only included; the DRF adapter's `requirement_of`
builds one `Requirement.unchecked`.
The core trusts only `GrantsLeaf` and the DRF `ViewLeaf` (and a subclass
overriding neither `has_context_permission` nor `reads_each_context`) to ask
the grants: any other leaf but a type's hooks (`HookLeaf`, which count as
asking none and get none asked beside them; a subclass or instance
overriding `contexts_for` or a `has_*` check is no hook) gets them asked
beside it and counts as asking none; register another leaf class, or an
overriding subclass, with `core.requirements.register_grant_asking_leaf`.
`readable_queryset` and `list_last_modified` filter by a resource's stored
contexts, so they refuse (`ImproperlyConfigured`) a leaf that may read
others (a `contexts_for` of its own, or a class not registered with
`core.requirements.register_stored_contexts_leaf`). The facade's `AnyOf`
options ask their request checks before their object checks, as DRF's `|`
does; the DRF views' list and readability (`meets_object_checks` without
`request_checks`) keep asking object checks alone.
A write runs through `core.writes`' steps, shared by every front end:
`check_write_request` (the body, then the route's request check),
`create_answer` (a list's POST) or `item_write_answer` (an item's PUT or
DELETE: the row looked up locked, its preconditions, then `write_item`,
which ninja's item routes call themselves once scrudful has evaluated the
preconditions), each answering a `WriteAnswer`; JSON is written as DRF's
renderer writes it, without DRF, by `core/json.py`.
The optional app `scrud_django/outbox/` (label `scrud_django_outbox`, opt-in
through `INSTALLED_APPS`) records the types listed in `SCRUD_OUTBOX["TYPES"]`
as `OutboxEvent` rows in the write's transaction (action policies, below,
also live there).
Put new domain logic in `core`, not in a view; per-type hooks are
`core.types.TypeOptions`.

`scrud_django/ninja/` is the default adapter (django-ninja is a base
dependency; `scrud_django.ninja.api(types=[...])`, which `scrud_django.urls`
builds with none of an app's own types). Its handlers call only the core
(`scrud_django/core/`: the facade above, `core.lists`, `core.collections`,
`core.computed`, `core.writes`, `core.urls`, `core.bodies`, `core.types`,
`core.errors`, `core.documents`, `core.versions`) and the registration and
service-catalog lookups (`scrud_django.registration`'s
`get_resource_type_for`, `type_db`, `write_db`; `scrud_django.services`): no
domain logic lives there, and a handler that needs something the core lacks
adds it to the core with a core test. It authenticates with scoped-rbac's
`resolve_user` (the `SCOPED_RBAC["NINJA_USER"]` hook, else `request.auth`
(only on a router added with its own `auth=`), else the session), not DRF's
authentication classes unless that hook is the opt-in
`scrud_django.drf.auth.drf_user`, which runs them (see the README). It answers as the DRF routes do,
and `tests/test_front_end_parity.py` is the proof (the same exchanges
replayed against both, compared exactly); the generic suites take the
`front_end` fixture and run on both. It serves the UI's types and the
studio's computed types (`ui.types.ui_type_specs()`,
`ui.studio.computed.studio_computed_type_specs()`) when their apps are
installed, unless `api(ui_types=False)`.

`api(label=...)` builds an API version, identified by its label
(`version=` stays django-ninja's OpenAPI `info.version`), ninja only
(README "Versioned APIs"; spec
`docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md`):
`scrud_django/ninja/versions.py` (`ApiContext`, the context own-model
router factories are called with; `ScrudNinjaAPI`, what `api()` returns;
`serve_version`, which runs every route of a version under its serving
label and adds its deprecation headers) and `scrud_django/core/versions.py`
(the label registry, `ApiVersion`, and the serving label, `serving_as` /
`serving_label`, which the core's per-version lookups read; a write records
`audit_label`, a route's own `audit_as` label kept apart from it, else the
serving one; on-commit workflow actions restore both). A version's
namespace is `scrud-<label>` unless `urls_namespace` names one, and its
links are reversed within its full
namespace (`core.urls.full_namespace`, `versioned_namespace`; outer
`include`s included), never falling back into another API's routes. The
registries that depend on a representation are kept per version
(`core.types`' options and slugs, the services catalog,
`core.documents`' generated schemas and contexts); the `ResourceType` row,
RBAC and workflow policies stay keyed by IRI, and a governed model has one
state whatever the version (`core.transitions.govern`, `governing`).
Unversioned `api()` keeps its registries and fallback order unchanged. The
`checks.py` checks `E014` (a version routed under several namespaces, or
declared and not routed), `E015` (a slug or IRI served twice in a version;
for a version built by `api()`, which refuses its own types colliding, it
sees only collisions involving an own-model router's prefix), `E016` (a
stored type's specs differing across versions, or its IRI served as a
computed type by another), `E017` (a governed model's state
differing across versions), `E018` (`rbac_context` placed differently in
the schemas versions generate for a type; a document callable raising a
database error when it calls it is the Warning `W011`) and `E019` (a version's type
routes that do not reverse in its namespace) cover versions, all with
`Tags.urls`; a stored type has one representation (spec) in the process,
unversioned or by any version: one differing from the first registered
for its IRI is `ImproperlyConfigured`, as is one IRI registered both as a
stored and as a computed type, whoever registers them (every json or
computed spec, and DRF's `computed_resource_type`, claims its IRI with its
kind: `registration.TypeSpec.register`, `check_representations`, before
`api()` registers anything; a built-in type's spec claims nothing, and
neither does a direct `ResourceTypeRegistration`; a failed
registration, or unversioned `api()` build, withdraws its own claims,
and with them the row writes it left pending on a database error
(`registration._DEFERRALS`), while its hooks and catalog entry (and a
failed build's written row) stay, follow-up `failed-build-leftovers`;
between unversioned registrations alone hooks
keep `register_type_options`' rules), so E016 sees them only should that
check be bypassed, and inside a version no lookup answers from another
version's registries. The UI
binds to one version, `SCRUD_UI["API_VERSION"]`
(`scrud_django/ui/conf.py`), and `scrud_django_ui.E003` reports when it
cannot (a label naming no version routed once, a `SCRUD_UI` that is not a
mapping, or none set among several APIs one of which is a version, binds
it to no API, `UNBOUND`, never another; UI code finds a type's routes
with `ui_route_name` / `ui_reverse`, not
`api_route_name(namespace=ui_namespace())`). `ModelWorkflow.write` and
`.delete` are the entry point of a hand-written route (a plain
`NinjaAPI`'s) writing a governed model; they check no conditional-request
precondition (follow-up `model-workflow-write-if-match`).
Fixtures: `tests/versioned.py` and `tests/versioned_urls.py` (which the
README shows, `tests/test_readme_versioned.py`); a URLconf a test imports
builds and registers its versions process-wide, so a test URLconf takes
labels of its own unless it is one of those.

`scrud_django/core/families.py` and `scrud_django/ninja/families.py` serve
types defined at runtime (README "Types defined through the API"; spec
`docs/superpowers/specs/2026-12-04-type-families-design.md`): a family is a
prefix of type IRIs, declared in code (`scrud_django.families.type_family`)
or stored as a `TypeFamily` resource, and a stored `TypeDefinition` creates
the `ResourceType` row (`registration.store_type`) and documents of a type
under one (`core/type_definitions.py`, `core/type_families.py`: the write
hooks of the two built-in types, `families.family_type_specs()`, served by
every `api()` unless `families=False`, which `based_on` carries). One
family router per API, mounted last, matches `type_slug` with a fall-through
path converter (`served_family_type`: a slug no fixed route of the API or the
UI owns), so code-declared types and own models never change; links of family
types go through `core.urls.type_reverse`, within the serving version, and
`registration.code_claimed` / `claimed_iris` keep a definition off an IRI code
claims (`scrud_django.W012` reports a family stored before the claim). The
lookups read the database uncached (follow-ups `family-request-cost`,
`family-write-races`); DRF has the same router
(`scrud_django/drf/families.py`: `family_urls()`, the last route of
`scrud_django.drf.urls`, served by `FamilyResourceViewSet`).

`scrud_django/ui/` is the third front end of the core, the htmx UI: plain
Django views (`scrud_django/ui/pages.py`), routed by `scrud_django.ui.urls`
(the app includes it last at `/` with no namespace argument; it is
`scrud_ui:list` (`slug`) and `scrud_ui:detail` (`slug`, `pk`), the CSS and JS
files, and the studio at `studio/`, namespace `scrud-studio`), read and write
through the core and answer HTML through the neutral `render_html`
(`scrud_django/ui/html.py`). `/api/` is JSON only (DRF's browsable API still
answers a browser's `Accept` on DRF); a published branch's prefix maps to the
UI views and serves no JSON, and a branch cannot be published at `/`. htmx
writes go to the UI URLs and answer HTML. Pages and the studio authenticate
with Django's session user only (tests use `force_login`, not DRF's
`force_authenticate`) and enforce CSRF with `csrf_protect`. Embeds and the
studio call the core too; nothing dispatches a DRF viewset in process.

An app's own models get the workflow through `scrud_django/core/signals.py`
(the signals and action runner, neutral of `Resource`),
`scrud_django/core/decisions.py` (the `WorkflowDecision` types, the per-context
computation both the check and unchecked saves use, and the hand-off of a
checked decision to the save, `applying` and `take_pending`; `Resource.save` and
`ModelWorkflow.save_checked` send the decision in `scrud_post_save`),
`scrud_django/core/transitions.py` (`Transitions`, `govern`, `checked_save`,
and the receivers logging unchecked saves of governed models) and
`scrud_django/ninja/workflow.py` (`workflow_check` and `ModelWorkflow`, which
composes with scoped-rbac's ninja blocks). `tests/own_models.py` is the tested
router the README shows (`tests/test_readme_own_models.py`). A stored
`WorkflowPolicy` is in the legacy form (states of its own) or the revisioned
form (#62, README "Policy revisions and adoption"):
`scrud_django/core/policy_revisions.py` holds the rules of drafting the
immutable, numbered `WorkflowPolicyRevision`s and of the revisioned form,
`scrud_django/core/adoption.py` the stranded-instance check (409, resources
and governed own-model rows) of an adoption (a PUT changing `adopted`, or converting a legacy policy), run
under the `WorkflowPolicy` type lock (`workflow.lock_workflow_policy_type`,
taken by `core.writes.serialized_policy_save`), and
`workflow.workflow_policies_for` stays the one lookup, answering a
revisioned policy by its adopted revision.

A third form, the domain form (#70, README "Workflow flows shared through
roles"; spec `docs/superpowers/specs/2026-12-16-workflow-policies-by-role-design.md`),
is a *flow*: a `domain` (type IRIs and family prefixes) in place of
`resource_type`, revisioned, identified by its URN (`core/urns.py`; the
content's `urn`, mirrored into the unique `Resource.urn` column by
`Resource.save`), never found by `workflow_policies_for`: it applies only
through `scrud_workflow` grants naming it in `policy`.
`scrud_django/core/flows.py` (read its docstring) is the one place a
requester's flows are found: `resolve_reference` (a URN or a relative URI
of any API's `workflow-policies` detail route), `flow_of`, `covers`, and
`requester_flows`, which reads the requester's role assignments and the
settings defaults directly (never scoped-rbac's merged policy, which drops
conditions beside an allow-all node), cached per request; a superuser has
none. The write check (`core/workflow.py`) computes the transition under
each flow per context and sets them for the operator
(`core.authz.checking_flows`; a flow grant's `when` reads that flow's facts,
`authz.asked_flow`), records `ContextDecision.flows` (`flows_only` entries
where no type-bound policy applies, whose `policy` is `None`), and
`core.moves` (`Move.policy`), my-work, the outbox's events
(`flow_transitions`) and action runs (trigger `workflow`, `revision`) read
the same flows. A transition's `requires` (#73) is evaluated for a flow in
`authz._flow_allows` only under `authz.finding_flows`, which the write check
(`core/workflow.py`) sets and `core.moves` never does; a type-bound policy's
is asked by `core.workflow.authorize`. In reverse, `roles_naming` and
`contexts_using` (contexts a role naming a flow is assigned in, or
`ALL_CONTEXTS`) feed the adoption of a flow's revision (`core.adoption`,
`domain_types`), the delete refusal, and the checks `scrud_django.W022` (a
flow's states or transition requirements read a property a domain type's
schema lacks) and `W023` (a role's bad `policy`).

The operation's facts that grant conditions read (#60) live in
`scrud_django/core/facts.py` (read its docstring): scoped-rbac's
`SCOPED_RBAC["REQUEST_FIELDS"]` hook `request_fields`, installed as scoped-rbac's
default when the setting is unset (`ScrudConfig.ready`, `conf.DEFAULTS`); an
app's hook must declare `extends = True` and call it, or the system check
`scrud_django.E020` fails (`manage.py check`, `runserver`, `migrate`). A write records `stored` and
`proposed` on its request (`record_write`, once the body and then the row are
known; cleared by `write_scope`) and the record lives on the first request
that created it. Checks are scoped positively by marks: `the_writes_checks`
(the write's own checks read its record), `reading_stored` and
`reading_unstored` (a stored resource reads as `stored`; a draft reads null),
`before_the_lookup` (`stored` and `prior_states` are `UNKNOWN`); any other
check during a body-carrying request reads null (fail closed), and
`http.GET`/`http.HEAD` checks always read `stored`. `core/refusals.py` resolves a
refusal's `reasons` before the block that read the facts ends, and
`told_to_readers` (ninja) / `record_kept` (filters) keep them from non-readers
and from leaking between checks. `core/cel_functions.py` registers `changed`.
An item route's request check defers what it cannot decide
(`core.requirements.checking_item_request`, DRF `ItemRequestDefers`): the
object, workflow and post-save checks decide, and DRF marks the object check
owed, so a view that never runs it raises `ImproperlyConfigured`
(`refuse_owed_object_check`) rather than allowing. An own model's routes
(`ModelWorkflow.covered`) ask scoped-rbac's strict request check before the
lookup (`decided_before_the_lookup`) and decide what it cannot on the row,
running the hook under `after_the_lookup` (`stored` the row, and its
`to_cel()` fields over the request check's resource); `write` and `delete`
leave it to their object check under the lock. A row read as `stored`
(`_as_read`, `after_the_lookup`) is a governed row's workflow state
(`core.transitions.governed_state`), any other model instance's
`to_cel()` or `{}`, never null. A covered item hook's `lookup` must be a
path parameter of its route (else `ImproperlyConfigured`), a hook that
loads another row than the covered lookup's raises `ImproperlyConfigured`,
and a row the covered lookup misses runs the hook under `after_the_lookup`
with `before_the_lookup` inside it (`stored` `UNKNOWN`: a condition reading
it refuses, a 404). DRF's `GenericViewMixin` object check runs under
`reading_stored`, a PUT's or PATCH's under `writing_stored` (the row as
`stored`, the body as sent as `proposed`), and its request check under
`after_the_lookup` (`stored` null, `proposed` the body); it stays strict
(follow-up `own-model-drf-request-check`). Every mark that gives a write's
facts is scoped positively (`WriteFacts.covers`: the write's action, its
type, its item): `checking_operation`, `writing_stored`,
`after_the_lookup` and the record; any other check during a body-carrying
request (an app's permission class asking of another type) reads null
facts. scoped-rbac's blocks without `covered`
still read null facts in a PUT's checks (follow-up
`own-model-blocks-unmarked-writes`).

Which workflow moves a user may make on a resource now (#61) lives in
`scrud_django/core/moves.py` (read its docstring): `may_act`, `may_act_on`
and `actionable` answer each move yes, no or depends (`Answer`), as the whole
PUT making it would be decided without its body: the PUT's object check on
the stored content (`core.resources.stored_write_decision`), then the
workflow check in every context of the content, with the write's own
decision code. They ask on a private asking request (`_asking_request`:
method PUT, the user, `like`'s host and scheme; no session, headers, body,
auth or `resolver_match`), never the caller's, which they neither mark nor
write; `grants_only` asks a superuser as a non-superuser copy, never saved.
`core.facts.asking_move` marks the hypothetical move's facts (`stored` the
content, `proposed` `UNKNOWN`), and `core.authz.answering_undetermined` makes
a `scrud_workflow` `when` that reads an unknown fact, or whose
`REQUEST_FIELDS` hook fails, undetermined rather than a refusal (asking
only, never a write). Each context's grants are decided by
`core.authz.decision_in_context`, shared with `GrantsLeaf`'s object check
(one decision for the route and `may_act`). `core/my_work.py` is the compute
of the computed `my-work` type (`scrud_django.families.my_work_type_spec`,
served by every API serving families): `my-work/mine/` lists the family
instances the requester may GET and move along on their own grants, at most
`SCRUD_MY_WORK_MAX_ROWS` examined (follow-up `my-work-cost`).

Action policies (#63, README "Action policies"; spec
`docs/superpowers/specs/2026-12-12-action-policies-design.md`) are stored
`ActionPolicy` resources whose rules act on a write's workflow decision,
all in the outbox app, which imports nothing from DRF: `outbox/conf.py`
(the `SCRUD_OUTBOX` keys `BASE_URL`, `API_VERSION`, `ACTION_KINDS`,
`ACTION_MAX_ATTEMPTS`, `ACTION_LEASE`), `policies.py` (the type's spec,
`outbox_type_specs()`, its `prepare_write` validation, the 400
`ActionPolicyInvalidError`, and `recipients_of`, the raw CEL of `to`),
`triggers.py` (the states a `ContextDecision` enters, `Trigger`),
`recording.py` (`record_action_runs`, the second `scrud_post_save`
receiver, own `dispatch_uid`, writing `ActionRun` rows in the write's
transaction), `resolution.py` (at send time: still there, recipients, the
GET and `only_if_may_act` checks, the link, under
`SCRUD_OUTBOX["API_VERSION"]`), `sending.py` (`send_actions`: a lease
claim, then each run worked with an `ActionDelivery` per recipient, at
least once), `requests.py` (the sender's request from `BASE_URL`),
`kinds.py` (`EmailKind`, `Action`, `NoAddress`), `checks.py` (`E022`,
`E023`, `W016`-`W019`) and `scrud_outbox_send` (actions before events,
`--actions-only`, `--events-only`). The core wiring: ninja's
`api(action_policies=...)` serves the type (unless `False`, carried by
`based_on`), DRF registers it in `scrud_django/drf/outbox.py`
(`ActionPolicyViewSet`, imported by `drf/urls.py` only when the app is
installed), and `core.urls.type_routed` asks whether `type_reverse` would
find a route without logging at ERROR. Tests: `tests/test_action_*.py`
(the helpers in `tests/fixtures.py`, `ACTION_PREFIX` on), end to end in
`tests/test_action_notification.py`.

## Commands

Python 3.13 is pinned in `.python-version`; CI covers 3.11-3.13, not 3.14 (the
suite passes on it locally). The default uv or system Python may be 3.14, so
leave the pin. Always go through `uv run`, which syncs the project environment
first (CI uses `--locked`; these commands do not, so the allow rules in
`.claude/settings.json` match them exactly).

Run these directly. Each is pre-approved in `.claude/settings.json` by an
exact-match allow rule (one rule per command line below, no wildcards) and runs
without a prompt:

```bash
uv run pytest
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run python manage.py check
uv run python manage.py makemigrations scrud_django --check --dry-run
uv run --group docs sphinx-build -W -b html docs docs/_build
```

The docs build treats warnings as errors; its first run installs the `docs`
dependency group, which needs network access. The read-only `git status`,
`git diff`, `git diff --stat`, `git diff --cached` and `git log --oneline -20`
are pre-approved the same way.

Any other pytest invocation prompts, because the rules are exact. That includes
a single test, which is the usual way to run one while working:

```bash
uv run pytest tests/test_rest.py::test_resource_get_list
uv run pytest -q --reverse
SCRUD_TEST_NO_DRF=1 uv run pytest -q
```

`--reverse` (from `tests/conftest.py`) runs the suite in reverse order, as CI
also does. `SCRUD_TEST_NO_DRF=1` runs it without DRF (`tests/no_drf.py` blocks
its imports, `tests/settings.py::without_drf`), skipping the `drf`-marked tests.

The migrations check over both apps (`scrud_django` and the outbox app)
prompts, as it is not an exact allow rule; CI and the Makefile run this
two-app check:

```bash
uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run
```

These write files or touch the environment, so they prompt. Run them on the
files you touched only; `ruff format .` and `ruff check --fix .` over the whole
repo rewrite files you did not mean to edit, and `uv sync` can rewrite the
environment:

```bash
uv run ruff check --fix <files>
uv run ruff format <files>
uv sync
```

The `Makefile` (`make test`, `make lint`, `make format`, `make docs`,
`make migrations-check`) is for humans; Claude should use the raw commands.

The suite on PostgreSQL, MySQL or MariaDB (these prompt too; start a
throwaway container, named for your task, on a free port, and remove it
after). The MySQL driver, mysqlclient, is not a dev dependency: add it with
`--with`, never `uv add`:

```bash
SCRUD_TEST_PG_HOST=localhost SCRUD_TEST_PG_PORT=<port> uv run pytest -q
SCRUD_TEST_MYSQL_HOST=127.0.0.1 SCRUD_TEST_MYSQL_PORT=<port> \
  SCRUD_TEST_MYSQL_PASSWORD=<pw> uv run --with mysqlclient==2.3.0 python -m pytest -q
```

Run the MySQL suite as `python -m pytest`: a bare `pytest` can resolve to the
project venv's entry point (through mise shims or `PATH`), outside the
`--with` overlay, and fail with "No module named 'MySQLdb'".

On macOS, mysqlclient builds against Homebrew's MySQL client, which cannot
log in to MariaDB (it lacks the `mysql_native_password` plugin). Run the
MariaDB suite in CI's image instead
(`ghcr.io/astral-sh/uv:0.9-python3.13-bookworm-slim` plus `build-essential
default-libmysqlclient-dev pkg-config`, on a docker network with the server),
as the `test-mysql` job does.

Demo app (ninja only, no DRF: the API at http://127.0.0.1:8000/api/, such as
`/api/todo-lists/<pk>/`, and the UI's pages at `/<slug>/<pk>/`, such as
`/todo-lists/<pk>/`; sign in with Django's own login at `/accounts/login/`, a
session that the API, the UI pages and the studio all read; the API takes no
Basic auth):

```bash
cd demo
uv run python manage.py migrate
uv run python manage.py seed_todo_demo
uv run python manage.py createsuperuser
uv run python manage.py runserver
```

The seed prints the list's UI URL (`/todo-lists/<pk>/`) and the self-hosted
studio's workbench URLs (sign in as `author`/`author`): `/workbench/ui-branches/<pk>/?ui-scope=studio&ui-mode=view`.

CI is `.gitlab-ci.yml`: lint, migrations check, docs build, tests with
coverage on 3.11-3.13 (then again with `--reverse`), the suite without DRF
(`test-no-drf`, `SCRUD_TEST_NO_DRF=1`), the suite on PostgreSQL
14 via `SCRUD_TEST_PG_*` (`test-postgres`) and on MySQL 8.4 and MariaDB 11.4
via `SCRUD_TEST_MYSQL_*` (`test-mysql`), a package build/README/installed-
wheel check, and a version check on release merge requests into `main`. Run the lint and test
commands above before committing. Work merges into `develop` (the default
branch) with no version bump. Releasing is a merge request from `develop` into
`main` (protected): `version-check` runs only on those, and publishing to PyPI
runs in CI when a merge to `main` carries a version not yet on PyPI
(`scripts/release.py`), and fails for one lower than PyPI's latest; never run
`uv publish` locally or create release tags by hand. The old `master` history
(to 2021) is kept in the `legacy-master` tag.

## Test conventions

Tests use safetydance 0.5 and safetydance-django 0.1 (`Given`/`When`/`Then`).
See `tests/test_conditional.py` for the idiom.

- Decorator order is `@pytest.mark.django_db` first, then `@test_context`
  directly above the function (the order every test module uses).
- Custom steps live in `tests/steps.py` only.
  `tests/conftest.py::pytest_configure` imports that module after
  `django.setup()` so the steps register before collection. Test modules that
  use them also `from .steps import *`; the module is imported once, so steps
  are not registered twice. Never define steps in `conftest.py` (importing it
  first would register them before Django models are usable).
- `@context_data` fields become test-context attributes. A field name must not
  shadow a pytest fixture name, or it collides with the fixture.
- Test modules star-import safetydance and steps; ruff per-file ignores for
  F403/F405 in `pyproject.toml` exist for that. Keep the idiom.
- Tests must pass in any order and alone. Connect signal receivers per test
  (`setUp` with `addCleanup`, or a fixture that disconnects), never in
  `__init__` or at import: pytest builds `TestCase` instances at collection.
  Importing the URLconf (`reverse()`, `checks.run_checks()`) registers
  resource types in the database, so such a test needs `django_db`.
- Never weaken an assertion to make a test pass. When behaviour changes, add
  explicit new assertions for the new behaviour (status code, headers, body) and
  say why in the commit message.
- A real bug you are not fixing now goes in `docs/follow-ups.md` as a section
  with an anchor (`<a id="short-slug"></a>` then `## short-slug: title`), and the
  test that would expose it is described there.
- A test URLconf that declares an API version label differently from another
  needs a label of its own, or a `_reset_version` of the label (a label's
  declaration is fixed for the process; `README.md`, "Versioned APIs").

## Gotchas

- Settings come from one place: `tests/settings.py::SETTINGS`. `conftest.py` and
  the root `manage.py` both call `settings.configure(**SETTINGS)`; there is no
  settings module on disk and no `DJANGO_SETTINGS_MODULE`. Add settings there.
- Request bodies are JSON-only (`parser_classes = [RbacJSONParser]` in
  `scrud_django/drf/views.py`): form or multipart bodies get 415.
- Tests run on in-memory SQLite unless `SCRUD_TEST_PG_HOST` or
  `SCRUD_TEST_MYSQL_HOST` is set (CI's `test-postgres` and `test-mysql`; see
  `tests/settings.py`). Code the tests exercise must work on all four
  databases. MySQL and MariaDB differ in ways tests trip on: their default
  collations ignore case, accents and trailing spaces (contexts are stored
  as bytes, `scrud_django.models.fields.ContextField`); a TRUNCATE (`flush`
  with its default `reset_sequences`) commits the test's transaction;
  `bulk_create()` returns no keys on MySQL; SQL text quotes names with
  backticks (build expected SQL with `connection.ops.quote_name`); and
  MariaDB's JSON column refuses documents nested 32 levels or more.
- The root `manage.py` reads the same settings: with `SCRUD_TEST_PG_HOST`
  (or `SCRUD_TEST_MYSQL_HOST`) exported it uses that server's real database
  (`SCRUD_TEST_PG_NAME` or `SCRUD_TEST_MYSQL_NAME`, default `scrud`, not
  pytest's `test_` copy), so a `migrate` or a write there persists. Unset it
  (or point it at a throwaway server) before running `manage.py`.
- Migrations must keep the migrations check above clean. If a model change needs a
  migration, generate it with `uv run python manage.py makemigrations scrud_django`
  (`scrud_django_outbox` for the outbox app's models)
  and commit it with the model change.
- The `api.openteams.com` IRIs (JSON-LD contexts, schema and type identifiers)
  are part of the API's semantics and stored data. Do not rebrand or "fix" them.
- Lists filter by `ResourceContext` rows, which `Resource.save()` (raw
  saves included) keeps in step; `QuerySet.update()`, `bulk_create()` and
  `bulk_update()` do not. `manage.py scrud_sync_contexts [--check]` compares
  and re-syncs them, and the `scrud_django.W004` database check reports
  resources with no row. Tests that write resources should go through
  `save()` or `ResourceRegistration`.
- The `demo/` project has its own settings and creates `demo/db.sqlite3`, which
  is gitignored; do not commit it.
- `ruff format` uses `quote-style = "preserve"`; do not mass-convert quotes.
- Known issues and deferred bugs are listed in `docs/follow-ups.md`; read it
  before assuming odd behaviour is new.
