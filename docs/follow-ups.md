# Follow-ups

Open follow-ups come first; the entries under `# Decided` are limitations
kept by a decision, each saying what was decided and why, and those under
`# Done` were fixed, each citing its commit. Record a new known
issue or deferred bug here, above `# Decided`, as a section with an anchor
(`<a id="short-slug"></a>` then `## short-slug: title`).

<a id="adopted-revision-read-race"></a>
## adopted-revision-read-race: a write can read a policy and its adopted revision across an un-adopt and a revision delete

`workflow_policies_for` (`scrud_django/workflow.py`) reads a revisioned
`WorkflowPolicy` (`stored_policies_in`) and then, in a second query, the
revision it adopts (`core.policy_revisions.adopted_revision`). Neither read
takes a lock, and ordinary writes do not take the `WorkflowPolicy` type
lock. Suppose a concurrent transaction un-adopts the revision (or adopts
another) and then deletes the old revision, and it commits between the two
reads. On READ COMMITTED (PostgreSQL's default) the write then sees the
policy as it was, still adopting N, and finds no revision N. The lookup
raises `ImproperlyConfigured` ("adopts N, which is the number of none of
its revisions"), and an ordinary instance write answers 500.

Test: on PostgreSQL, patch `scrud_django.workflow._adopted_revision` so that
before it reads, another connection commits a PUT of the policy with
`adopted: null` followed by a DELETE of revision N. Then PUT an instance of
the governed type in the policy's context. It answers 500 today. It should
be decided under the policy's state at one point in time, either under
revision N or under the settings default.

Fixes to consider: read the revision in the same query as the policies (a
join or subquery on `content__policy` and `content__revision`); or treat a
missing adopted revision found after the policy as a retry of the lookup.

<a id="adoption-create-race"></a>
## adoption-create-race: a create committing during an adoption's check is not seen

An adoption of a `WorkflowPolicy` revision (or of none, putting the settings
default in effect) is refused when it would strand an instance of the
policy's type in its context (`scrud_django/core/adoption.py`,
`check_adoption`). The check reads the instances with their rows locked
(`select_for_update`), so an update of one waits and is then decided under
the policy the adoption put in effect. A create takes no lock the check
holds: an instance created under the old policy, committing between the
check's scan and the adoption's commit, is not seen, and may be stranded
under the new one (its next write refused as in no state, or in several).
The same holds for a resource moved into the policy's context in that
window: it was not a candidate when the keys were read. It holds for the
rows of an app's own models governed under the policy's type too
(`stranded_rows`): a row inserted, or moved into the context, after the
scan read the model's keys is neither locked nor checked. Locking the
governed type's row, as `registration.type_locked` does for conditional creates,
would not close it: that lock is `FOR NO KEY UPDATE` on PostgreSQL, which
does not block the `FOR KEY SHARE` of a create's foreign key check on the
type row.

Test: on PostgreSQL, pause a create of a governed instance after its insert
(a patched `Resource.save` waiting on an event), in a state the new revision
lacks; meanwhile adopt that revision on another connection, which answers
200; then let the create commit. The instance is stranded today. It should
either wait for the adoption and be decided under the new revision, or make
the adoption refuse it.

The same test with a governed own model (`tests.Article` under
`tests://Article`, created through `ModelWorkflow.write` or
`checked_save`) strands the row the same way.

<a id="adoption-cross-database-commit"></a>
## adoption-cross-database-commit: an adoption and the rows it locks on another database do not commit atomically

An adoption checks the rows of an app's own models governed under the
policy's type on the database each model is written on
(`router.db_for_write`; `scrud_django/core/adoption.py`, `stranded_rows`),
which may not be the policy's. The save opens a transaction on each such
database before the policy's (`scrud_django.core.writes.enclosing`, from
`save_checked`) and ends it after the policy's has ended, so the rows' locks
are held until the adoption has committed and an update of one waits for
it. There is no two-phase commit: the policy's database commits first, then
the other. A failure between the two (the other database's commit failing,
the process dying) leaves the adoption committed; since the other
transaction only read and locked rows for the check, nothing is lost there,
but anything else the request wrote on that database inside it (a receiver
or `after_write` hook writing there) is rolled back while the policy's write
stands. The policy's rollback does not roll the other back either: when the
write answers an error without raising (a 409 rolled back through
`write_transaction`'s `rollback()`), the other transaction commits what was
written in it. And the other transaction is still open while the policy's
database runs its `on_commit` callbacks: a callback opening a
`transaction.atomic(using=<the other database>, durable=True)` block raises
(`RuntimeError`, a durable block inside an atomic one).

The locks are held past the policy's commit only when the outermost
`write_transaction` on the policy's database is the write's (every API
front end's) or `save_checked`'s own transaction is outermost. A caller
saving a policy in a transaction of its own on that database, which
outlasts both, commits after the other database's transaction has ended
(the lock window this closes is open again there), as does one opening a
transaction on the other database inside the write and keeping it open
across the save (`enclosing` then opens the transaction in its own block).

Test: with `tests.Article` routed to "other" (as
`tests/test_policy_adoption_own_models.py`'s `ArticlesOnOther`), on
PostgreSQL, adopt a revision through the API with "other"'s `commit`
patched to raise once the policy's database has committed: the policy
adopts the revision (200 or a 500 after the commit) while a write of
`tests.Article` made by an `after_write` hook on "other" is lost; it should
either commit with the adoption or roll the adoption back.

<a id="adoption-grant-scan"></a>
## adoption-grant-scan: adoption does not report grants naming dropped transitions

Adopting a `WorkflowPolicy` revision (`scrud_django/core/adoption.py`)
re-points every `scrud_workflow` grant in the policy's context: a grant's
`authorized_transitions` are names, looked up in whichever policy is in
effect, so a grant naming a transition the adopted revision lacks (dropped,
or renamed) then allows nothing, and an `on_transition` action keyed by such
a name stops firing. The adoption checks the instances
(`check_adoption`), but not scoped-rbac's roles: it neither refuses nor
reports the grants it leaves naming no transition. This was decided for
v1 (spec `2026-12-11-workflow-policy-revisions-design`, "Calls to check" 8:
adopting is the deliberate act, and the README warns); a scan or a warning
is a possible follow-up.

Test: a revisioned policy for the todo type (`tests://ToDo`) in "org"
adopting a revision with transition `submit`, a role assigned in "org"
whose `http.PUT` grant on the governed todo type (not on `WorkflowPolicy`)
is conditioned on `scrud_workflow` with `authorized_transitions:
["submit"]`, and a second revision renaming `submit` to `send`. Adopt the second revision. It answers
200 today and says nothing of the grant. A fix would report the grants (in
the response, a log record or a system check) that name a transition of
none of the policies in effect in their contexts.

<a id="server-side-revision-numbering"></a>
## server-side-revision-numbering: a revision stored server-side does not advance its policy's last_revision

A `WorkflowPolicyRevision` drafted through the API records its number as
its policy's `last_revision` (`core.policy_revisions.record_revision`,
under the type lock). One stored server-side
(`ResourceRegistration.register`, `loaddata`) does not: the policy's
`last_revision` stays where it was, so the next API draft is told to send
the same number and is accepted, leaving two revisions of the policy with
one number in its context. `adopted_revision` then silently picks the one
with the lowest primary key (`revisions_of` orders by pk), for the lookup,
the adoption check and `refuse_delete` alike, and nothing reports it.

Test: draft revision 1 of a policy through the API, then
`ResourceRegistration.register` revision 2 of it with refusing states (the
policy's `last_revision` stays 1), then draft revision 2 through the API
with permissive states, which answers 201. Two revisions numbered 2 exist,
and adopting 2 applies the server-side one. A fix to consider: a Warning
database check reporting a policy with two revisions of one number in its
context, or with a revision numbered above its `last_revision`; or have
`ResourceRegistration` record the number as the API does.

<a id="revision-lookup-cost"></a>
## revision-lookup-cost: every governed write loads all of a revisioned policy's revisions

`workflow_policies_for` (`scrud_django/workflow.py`) answers a revisioned
policy by its adopted revision, read through
`core.policy_revisions.adopted_revision`, which loads every revision of the
policy
(`revisions_of`: full content, through a filter on the JSON
`content__policy`, which no index covers) and picks the adopted one in
Python. So every write of a governed type in the policy's context (and
every `may_act`, `actionable` and `my-work` answer) scans the revision
type's resources and reads all of the policy's revisions, a cost that grows
with the number of revisions drafted and with every policy's revisions in
the table.

Test: draft 200 revisions of a policy, adopt the last, and count the
queries and rows of one PUT of a governed instance
(`CaptureQueriesContext`): the revision read returns 200 rows today. It
should read one (filter on `content__revision` too, or index the pair, or
keep the adopted revision's key on the policy).

<a id="adoption-waits-test"></a>
## adoption-waits-test: no test shows an instance update racing an adoption waits for it

`check_adoption` (`scrud_django/core/adoption.py`) reads the instances of
the policy's type in its context with their rows locked, so that an update
of one committing while the adoption checks waits and is then decided under
the revision the adoption put in effect (README, "Policy revisions and
adoption"). The suite tests the refusal, and that an own model's rows
are read in locking batches, but no test runs the race itself, so a change that dropped the lock (or read the
instances without it) would go unnoticed.

Test: on PostgreSQL (SQLite has one writer), with a revisioned policy
adopting revision 1, under which a todo is in state `open`, and a revision
2 under which an update of it from `open` is refused: start an adoption of
2 on one connection and pause it after `stranded_resources` has locked the
rows (a patched `check_adoption` step waiting on an event); on another
connection PUT the todo; check that the PUT is blocked (still running after
a short wait), let the adoption commit, and assert that the PUT then
answers as revision 2 decides (refused), not as revision 1.

<a id="my-work-policy-readability"></a>
## my-work-policy-readability: my-work and may_act show a policy's states without asking whether the requester may read it

`my-work/mine/` (`core/my_work.py`) lists, for each instance, the `states`
it is in and its `exits` (each named by its transition and target state),
and `may_act` / `may_act_on` / `actionable` (`core/moves.py`) answer moves
by transition and state names. They take those names from the policy in
effect (a legacy policy, or a revisioned policy's adopted revision) without
asking whether the requester may GET the policy or the revision, whereas a
workflow error shows a policy's states only to a writer who may read it
(and, revisioned, its adopted revision). This predates revisions: it is so
for legacy policies too.

Test: a role in "acme" with `http.GET` and `http.PUT` on the todo type only
(no grant on `WorkflowPolicy` or `WorkflowPolicyRevision`), a policy for
the todo type in "acme" whose state names say something (`awaiting_legal`),
and a todo of the user's in it. GET `my-work/mine/`: its row names
`awaiting_legal` today. Decide whether names a requester may not read
should be withheld (as workflow errors withhold them), or whether state and
transition names are not policy content, and document the decision.

<a id="family-describe-links"></a>
## family-describe-links: describe-mode hypermedia documents of family routes name no schema or context links

A describe-mode (no request) hypermedia document of a family route
(`family-list`, `family-detail`) cannot name the type's schema and context
links: the route carries a `type_slug` path parameter and there is no type
without a request. Test: render the HSR document of the family routes of an
API with a stored family type; it has no `schema` or `context` link, as the
document of a code type has.

<a id="family-write-races"></a>
## family-write-races: concurrent family and definition writes can pass their checks together

The overlap and uniqueness checks of `TypeFamily` and `TypeDefinition` writes
(prefix overlap, slug and `type_uri` uniqueness, shadowing) read the stored
rows without a lock on the whole set, so two concurrent writes can each pass
and both land. The stored-resource scan of a new revision can likewise miss a
resource written concurrently, which the new schema then rejects. Test: two
threads POSTing definitions with one slug on PostgreSQL; both can answer 201
today.

The family router also reads its type (the path converter's
`served_family_type`) before the write transaction, unlocked, so a concurrent
revision or delete of the definition can leave the request acting on a stale
row: after a revision it writes against the old schema's row; after a delete,
a POST's resource names a type row that is gone, a foreign-key error (500).
Test: delete the definition between the converter's read and the POST's
write (a patched `served_family_type` that deletes it after reading); the
POST answers 500 today.

The family's hooks can be lost the same way: the viewset (DRF) or router
(ninja) uses the converter's row, but the hooks come from a later, separate
read (`type_options_for_slug`, which reads `served_family_type` again,
`core/types.py`), so if the definition is deleted or revised between the two
reads the hooks resolve to the default `TypeOptions()`. The family's
authorization hook leaves vanish and the request proceeds with grants alone,
on ninja and DRF alike. Test: define a family type whose code family has a
`checks` hook that refuses a write, patch `type_options_for_slug`'s read
(`served_family_type`) to delete the definition after the converter's read,
and POST; the hook does not run and the write is judged by the grants alone
(it should be refused, or the request should fail as the definition is gone).

<a id="drf-prepare-write"></a>
## drf-prepare-write: a DRF code type served by plain `ResourceViewSet` ignores its write and read hooks

On ninja a code type's `TypeOptions` hooks run on every request
(`core.writes`, `core.lists.list_queryset`, `core.resources.item_read`,
`type_router`'s routed `methods`). On DRF a type registered from a
`registration.json_resource_type_spec(..., options=...)` and served by plain
`ResourceViewSet` (`scrud_django/drf/views.py`, whose mixins read only the
type's `checks` and `object_checks`, `type_hooks`) ignores the others, so the
same type answers differently on the two front ends:

- `prepare_write`: never called; the body is saved as sent. Only the
  viewsets mixing in `scrud_django.drf.ui.UIContentValidationMixin` (the UI's
  types, `TypeFamily`, `TypeDefinition`) run it, and they run it in place.
- `methods`: not read; every method the view routes is served, and OPTIONS
  lists them all (a DELETE alone is refused 405, by `core.writes.destroy`).
  The UI branch versions' viewset sets `http_method_names` itself.
- `read_view`: not applied; an item's GET, a list's envelopes and both
  ETags are the stored ones.
- `list_rows`: not applied; the list shows every row the requester may
  list.
- `content_filter`: honoured only when set as `json_resource_type`'s
  `content_filter=` (which serves the type with `content_filtered_viewset`);
  set through `options=` alone, the list is not filtered.

Pre-existing; not from the family router. The family routes' view
(`scrud_django.drf.families.FamilyResourceViewSet`) honours them all, as
ninja's family router does, `tests/test_front_end_parity.py`'s
`test_hooked_family_routes_answer_alike` the proof; a fix here would give
`ResourceViewSet` the same steps (its `write_body`, `get_object`,
`filter_queryset`, `list_page` and `check_permissions`). Test: register a
type from `json_resource_type_spec(..., options=TypeOptions(prepare_write=...,
methods=frozenset({"GET", "HEAD", "OPTIONS", "POST"}), read_view=...,
list_rows=..., content_filter=True))` with `resource_type_urls(...,
viewset_class=ResourceViewSet)` on DRF and in a ninja `api(types=[...])`,
and replay the hooked family's corpus against both (`parity`): DRF saves
the body as sent, answers a PUT 200 and lists PUT and DELETE in `Allow`,
answers the stored content, and lists the rows `list_rows` hides,
unfiltered.

<a id="family-request-cost"></a>
## family-request-cost: family requests and pages make extra queries

On ninja and DRF alike, a family request reads its type, family and definition rows uncached, so a
family type's list page makes about 39 queries against about 19 for a code
type's (the per-row family lookup of a UI list page or embed is fixed:
`family_type_memo` decides once per list), and the services catalog's family listing is N+1 (one definition
lookup per type). Every definition or family write loads every definition
under the family (`definitions_under`) to check it, so a write costs in
proportion to the family's size. To be measured in the checklist app (S8)
before caching. Test: `assertNumQueries` on a family list page, on the
catalog with N family types and on a definition write in a family of N
definitions.

<a id="family-asgi"></a>
## family-asgi: family types are served only through the sync (WSGI) handler

Under ASGI (ninja and DRF alike) Django resolves a path on the event loop, where the database
cannot be read (`SynchronousOnlyOperation`). The family lookups
(`core.families.database_guarded`: the family router's path converter, the
UI's slug converter, the family fallbacks of `slug_for` and
`type_options_for_slug`) then answer as without families and log one
warning per process (`scrud_django.urls`): a family type's path is a 404
under ASGI, and every other path answers as it would without families.
Serving family types under ASGI needs the converter's lookup made without
the database on the event loop (a cache of served slugs, say), which is not
designed yet. Test: `tests/test_family_router.py::test_under_asgi_paths_answer_as_without_families`
with a defined family type's path expecting 200.

<a id="family-registries-never-forgotten"></a>
## family-registries-never-forgotten: `_reset_version` forgets none of the family registries

`scrud_django.ninja.api._reset_version` (tests only) forgets a version's
registrations, but not what its builds recorded for families: the fixed
slugs it noted (`core.urls._fixed_slugs`, by namespace), the family path
converter each build registered (`ninja.families.register_family_converter`,
one per build, process-wide in Django's converter registry) and the API noted
to mount a family router (`core.urls._family_apis`). A label declared afresh
keeps the earlier build's fixed slugs (refusing a definition slug only the
old build served) and its family API entry (`shadowed_route` resolving in a
namespace no longer routed). Test: build a version with a type `x`,
`_reset_version` it, build it again without `x`; a definition with slug `x`
is refused today.

<a id="fixed-slugs-of-unrouted-apis"></a>
## fixed-slugs-of-unrouted-apis: a slug any API ever built fixes is refused to every definition

`core.urls.note_fixed_slugs` keeps the first path segments a code-declared
route serves by API (its namespace), but `fixed_slugs()`, which
`core.type_definitions._check_slug` reads, answers their union over every
API built in the process, routed by the URLconf in use or not, and nothing
forgets them. So a definition is refused ("a route declared in code serves
'x'") for a slug only an API that serves no request fixes: one an
application built but did not include, or a test's. In the suite,
`tests/test_versioned_api.py::test_a_router_instance_needs_an_unversioned_api`
builds an unrouted API with a router at `plain/`; any later test defining a
type with slug `plain` was refused, on DRF and on ninja (it broke
`tests/test_family_router_drf.py` under `--reverse` until its later view
moved to `family-drf-plain/`). Fix: count only the fixed slugs of the APIs
the URLconf in use routes (`scrud_django.ui.conf.routed_apis` finds which).
Test: build
`scrud_django.ninja.api(routers={"plain/": Router()}, urls_namespace="unrouted", ui_types=False)`
without routing it, then post a definition with slug `plain` through
`tests.family_drf_urls`' `/api/type-definitions/`; it is refused today, and
should be a 201.

<a id="family-type-uri-collation"></a>
## family-type-uri-collation: the type row a definition deletes is found by a collation-loose `type_uri` match

`core.type_definitions._type_rows` finds a definition's type rows with
`filter(type_uri=...)`. On MySQL and MariaDB the default collation ignores
case (and trailing spaces), so the rows of another type whose IRI differs
only in case match too; the delete of a definition with no resources
(`after_definition_destroy`, `registration.delete_stored_type`) is the
destructive path that would act on them, and the in-use check and stored
resource scan read them too. Compare each row's `type_uri` exactly in
Python, as `families.definition_for` does. Test, on MySQL: store a type
`https://x.test/types/A` (code, say) and define `https://x.test/types/a`;
deleting the definition deletes both rows today.

<a id="family-later-routes-shadowed"></a>
## family-later-routes-shadowed: a route added after a definition exists is shadowed by it

A definition's slug is refused (on ninja and DRF alike, DRF's routes included) when its list path would shadow a later
route (ruling R7, `core.type_definitions.shadowed_route`), but only at the
definition's write, and only the list path and the item path with the key
`"1"` are sampled: a route added to the URLconf afterwards (a deploy adding a
view under the API's prefix), or one matching only other item keys or
literal sub-paths, is shadowed by the family router without a word. Suggest
a database check (`manage.py check --database`) running `shadowed_route`
over every stored definition, warning for each shadowed route. Test: define
a type `x`, then route a plain view at `<api>/x/`; the view is unreachable
and no check reports it today.

<a id="type-registration-alone"></a>
## type-registration-alone: a type-registration test fails when run alone

Not from this branch (it fails on `develop` too):
`tests/test_type_registration.py::test_a_type_not_registered_at_import_is_served_once_the_database_is_back`
fails when run alone and passes in the full suite. Test: run that test by
itself.

<a id="studio-push-list-delete"></a>
## studio-push-list-delete: an HTML list of pushes shows an applied push with a Delete button

An HTML list of `ui-pushes/` (`render_collection` in `render.py`) renders an
applied push with the edit form and a Delete button (the API's 409 protects
it); the `is_record` hook is applied only to a detail frame. Test: in
`tests/test_studio_promote.py`, GET `ui-pushes/` as HTML for a user who may
DELETE pushes, with an applied push stored; the item should have no
`hx-delete`, and has one today.

<a id="studio-branch-tools-squeeze"></a>
## studio-branch-tools-squeeze: opening the branch tools pushes the strip off the first screen

Opening Branch settings or New branch (above the panes) squeezes the panes to
their 14rem floor, and the page scrolls so the strip leaves the first screen.
At viewport heights up to about 700px the strip is one scroll away anyway, and
the 3.5rem chrome reserve in `.studio .studio-workbench` is a constant (wrapped
chrome links at narrow widths add overflow, and so do the branch banner the
page shows when its branch is not the published one and the safe-mode notice;
sizing the workbench from the space left, say with the page body as a flex
column, would fix all three). Test: a browser layout check at
1440x900 with Branch settings open; the document height should not exceed the
viewport.

<a id="studio-push-review-bookkeeping"></a>
## studio-push-review-bookkeeping: the review marks bookkeeping fields as changes

A create over an inherited row sets the target's `branch`, and its `base` and
`rbac_context` where they differ from the inherited row's (main's `""` context
against the target's own, say), and the push review marks them as changed.
They are real differences in the stored row but bookkeeping the author did not
change; consider de-emphasizing them. Test:
render the review of `alice-wip`'s `todo` override into `testing-admin` and
assert those fields are styled as bookkeeping, not as changes.

<a id="studio-promote-nested-scroll"></a>
## studio-promote-nested-scroll: a long review scrolls in two nested containers

The promote panel has its own bounded scroll and sits inside the strip, which
is bounded at 40vh with its own scroll, so a long review scrolls in two nested
containers. Test: a browser check that scrolling the review never scrolls
Apply out of view.

<a id="studio-client-picker-hrefs"></a>
## studio-client-picker-hrefs: the client tests build the picker links by hand

The node client tests' branch picker links are built in the harness, not taken
from the server-rendered picker (`tests/test_studio_workbench.py` pins the
server's shape separately), so the two can drift apart. Test: build the client
fixture from `studio:branch-picker` rendered by the server.

<a id="studio-push-page-embeds-twice"></a>
## studio-push-page-embeds-twice: a push's page embeds the push preview twice

A push's page (`studio:push`, `studio:push-view`) embeds
`ui-push-previews/<source>/?target=<target>` twice: the review (scope
`studio studio-push`) and "Preview after push" (scope `studio
studio-push-after`, `studio:push-after`). Each embed computes the push's
plan, so the second runs even when its `endpoints` are `null` and it
renders nothing. A viewer who may open the push but not `GET` its source or
target gets the push preview's 404 from both embeds: the same refusal shown
twice. Test: in `tests/test_studio_promote.py`, give a user `GET` on
`ui-pushes` (and `PUT`, for edit mode) but not on the source branch, render
the push's page in the scope `studio`, and count the 404 renderings of the
push preview; it should be one, and is two today.

<a id="studio-rule-editor-duplicate-prefix"></a>
## studio-rule-editor-duplicate-prefix: a new prefix with a taken key overrides the stored one silently

In the rule editor (`studio:stylesheet-editor`, `studio:rules`), the new
prefix row's IRI input is named `/prefixes/<key>` from the key the author
types. A key the stylesheet already has gives two inputs with that name;
`ScrudUI.buildBody` applies them in order, so the new row's IRI replaces the
stored one on Save, with no word. Test: in
`tests/test_studio_layer_client.py`, with the rules harness, type a key the
stylesheet already has (with another IRI) in the new prefix row and build
the frame's body; it should be refused as an invalid field (or the new row
named apart and reported) and today carries the new IRI under the old key.

<a id="studio-may-send-workflow-path"></a>
## studio-may-send-workflow-path: `may_send`'s workflow-only ("possibly") path is untested

`scrud_django.ui.authz.may_send` offers a control when the policy allows the
write outright or only inside a write's checks (a `scrud_workflow`
condition, which allows there, as `decisions_for` counts a "possibly" PUT).
Only the outright path is exercised by the studio's tests. Test: in
`tests/test_studio_computed.py`, grant a user `http.POST` on `ui-components`
only through a `scrud_workflow` condition in a working branch's context;
`ui-branch-items/<branch>/` should offer that user's `override` (and
`ui-branch-status` the promote `apply` when the same holds for `ui-pushes`),
and a user with no such condition none.

<a id="studio-reverts-to-pinned"></a>
## studio-reverts-to-pinned: `reverts_to` on a pinned view is untested

`ui-branch-items/<branch>@pinned/` lists the branch's own items with
`reverts_to` from `_beneath`, which reads the parent's effective items as
the branch shows them (`parent_state`), not as of the branching point the
pinned view shows. No test pins what a pinned view's own items say they
revert to. Test: in `tests/test_studio_computed.py`, give a working branch
an own item over one its parent changed after the branching point, and one
over an item its parent added after it; read the pinned items and assert
each own item's `reverts_to` against what deleting the row would show on
the branch (and decide whether a pinned view should offer it at all).

<a id="studio-preview-nested-embeds"></a>
## studio-preview-nested-embeds: nested embeds in a view-mode preview are untested

A preview requested in view mode renders its embeds in view mode
(`embed-preview-mode`, fixed in this release), and the studio's previews
embed editable resources. The tests cover one level: an embed inside an
embedded resource (depth 2 or 3) in a view-mode `preview` or `live-preview`
is not exercised, so a nested embed that went back to the user's own mode
(an edit form, array operations) would not show. Test: in
`tests/test_studio_live_preview.py`, preview a resource whose component
embeds a resource whose component embeds another the user may `PUT`, in
view mode; the inner frame should be a view (no `hx-put`, no
`data-scrud-array-op`).

<a id="studio-items-pane-cost"></a>
## studio-items-pane-cost: the items pane's cost grows with the branch's items

`ui-branch-items/<branch>/` (the workbench's Items pane, fetched again after
every write) evaluates `may_post` once per item it does not own (the
`override` action: a policy evaluation each) and reads `_beneath` (the
parent's effective items, `parent_state`) once per kind that has rows. Both
are linear in the items per render, which is fine at the sizes the studio
targets and not measured beyond them. Test (a budget, not a bug): in
`tests/test_studio_computed.py`, with `django_assert_max_num_queries`, read
the items of a branch with 10 and with 100 inherited components; the query
count should not grow with the item count (the policy evaluations are in
memory).

<a id="ui-inflight-test-real-htmx"></a>
## ui-inflight-test-real-htmx: the in-flight refusal is tested with htmx's events stubbed

`scrud-ui.js` refuses a frame's request while its previous one is in flight
(`htmx:confirm`), says nothing when the refused request would send the body
already in flight, and settles the frame on `htmx:afterRequest` or
`htmx:onLoadError`. The node tests (`tests/test_ui_client.py`) call those
handlers with hand-built events in the order htmx 2.0.4 fires them, since
the suite has no DOM for the vendored `htmx.min.js` to run in (no jsdom). A
change in htmx's order (confirm before or after `beforeSend` for the same
request, which events a throwing swap fires) would not show. Test: drive the
vendored htmx in a real DOM (jsdom, or the browser acceptance run) on a frame
with one text field; type, press Enter (change, then submit), and assert one
PUT and no "not sent" notice; then type, click Move up during the save, and
assert the notice.

<a id="embed-literal-path-save-check"></a>
## embed-literal-path-save-check: a literal non-resource embed path is refused only at render

The spec (R9) asked that an embed whose path is a literal that is not a
resource URL be refused when the component is saved. Only the render-time
refusal is implemented, so such a component saves and then renders the
refusal notice. Test: in `tests/test_ui_embeds.py`, PUT a component whose
template embeds a literal non-resource path; it should be a 400 and is a 200
today.

<a id="push-preview-write-grants"></a>
## push-preview-write-grants: the push preview does not check write grants

`ui-push-previews` lists what a push would write but does not check the user's
per-item write grants, nor the PUT on the source branch that applying the
push needs, so it cannot say whether the user may apply the push (the push
itself still checks them). Test: in `tests/test_studio_push_preview.py`,
preview a push as a user with GET on both branches but no write on one changed
item type; the response should flag that item as not applicable and has no such
field today.

<a id="mariadb-content-filter-padding"></a>
## mariadb-content-filter-padding: on MariaDB a list's query-parameter filter ignores trailing spaces

`ResourceContentFilter` (the lists of `ResourceViewSetGenericFilter`) keeps
the resources whose content's key equals a query parameter's value with a
JSON key lookup (`KeyTransform`). On MariaDB, Django compares the two
`JSON_EXTRACT` results as text in a collation that pads with spaces, so
`?name=foo` also lists a resource whose `name` is `"foo "` (and `?name=foo%20`
one whose `name` is `"foo"`). Case and accents are compared exactly, and
SQLite, PostgreSQL and MySQL (whose JSON type compares strings exactly) are
not affected. It narrows a list that is already RBAC-filtered, so it shows no
resource the requester may not read. Found in K4 with a throwaway test on
MariaDB 11.4 (`"foo"`, `"foo "`, `"FOO"` stored; `?name=foo` and
`?name=foo%20` each listed `"foo"` and `"foo "`).

Fix: on MariaDB, compare the values as bytes (for instance
`CAST(JSON_UNQUOTE(JSON_EXTRACT(content, path)) AS BINARY)` against the
value's UTF-8 bytes), or re-check the matches in Python. Test: in
`tests/test_rest.py`, store resources named `"foo"` and `"foo "` and assert
that `filtered-partner-profiles-list?name=foo` lists only the first and
`?name=foo%20` only the second; it fails on MariaDB today and passes on the
other databases. The same padding applied to `stored_policies_for`'s
`content__resource_type` lookup, which now re-checks the type in Python.

<a id="type-registration-race"></a>
## type-registration-race: two processes starting at once can each store a new resource type

`ResourceTypeRegistration` (every resource type registered at startup, as
`scrud_django.urls` and `json_resource_type` do) looks the type up by its
`type_uri` and inserts it when there is none, without a lock or a unique
constraint on `type_uri`. Two processes starting together on a database
without the type (a fresh deployment) can both find none and both insert
one: the slug then has two rows. `get_resource_type_for` takes the highest
revision and, of rows of the same revision, the first stored (lowest primary
key), so every process now reads and stores resources under the same one,
and registration updates that one (before #18 each took whichever the
database returned first, so resources could be stored under either, and a
start could update a row no process read), and the other is left unused. Since 0.14.0
the lookup reads the write database, not a replica that may lag behind,
which narrowed the window from the replica's lag to the time between the
lookup and the insert. A registration that fails with a database error when
the URLconf is imported is retried when the type is next read
(`register_or_defer`, `retry_registration`), without holding the process's
lock (which guards the pending list only: held while the registration
waited for row locks in the database, it could deadlock with the thread
holding them), and stays pending until the reader's transaction commits. So
two threads of one process reading a pending type at once, or one reading it
while another's retry is not committed yet, can each register it, and for a
new type each insert a row, as two processes would. `json_resource_type`
and the built-in types now register in a transaction on `type_db()`
(`register_or_defer`, and `retry_registration`'s), without a lock. Fix: in
that transaction (and around a `ResourceTypeRegistration` made directly),
first take a lock (scoped-rbac's `conditional.lock_collection` of
`ResourceType`, which needs that transaction, or a row of its own) and look
up again under it, or add a unique constraint on `type_uri` (a migration;
check existing databases for duplicates first) and catch the
`IntegrityError`. Test: on PostgreSQL, with
`@pytest.mark.django_db(transaction=True)` (the threads' connections do not
see the test's transaction, and what they commit must be removed after),
run `ResourceTypeRegistration` for a new type in two threads that both pass
the lookup before either inserts (a barrier in a patched
`QuerySet.__bool__`, waiting after the fetch and only for the `ResourceType`
lookup by `type_uri`), and assert one row for the slug; it fails today.

<a id="json-resource-type-indexing-policy"></a>
## json-resource-type-indexing-policy: `json_resource_type` drops its `indexing_policy_resource`

`registration.json_resource_type` takes an `indexing_policy_resource`
argument but does not pass it to `ResourceTypeRegistration`. A type
registered with one (and no `indexing_policy_func`) has its indexing policy
set to `None` and saved at every start, clearing one stored before, so its
resources are indexed without one. `json_resource_type_spec` (the ninja
front end's `TypeSpec`) does not take the argument, so it cannot drop it
(passing it is a `TypeError`); fixing this adds it there as a keyword-only
argument. Fix: pass it through.
Test: register a type with `json_resource_type(..., indexing_policy_resource=<a
stored policy>)` and assert the stored type's `indexing_policy` is that
resource; it is `None` today.

<a id="hsr-context-less-types"></a>
## hsr-context-less-types: the HTTP Schema Resource of a type with a schema and no JSON-LD context is a 500

scrudful 0.10 builds each route's HTTP Schema Resource (HSR), which every
OPTIONS links to and every response of the route links after its own Links.
It refuses to build one whose `application/json` content has a schema link
and no RDF context link (`x-rdf-context` would be missing): the GET of that
HSR is a 500 (`scrudful.rest_framework._DataDependentError`), and
`manage.py check` warns `scrudful.W001` for the route. The JSON Schema
resource type (`json-schema`, registered with only a `schema_uri`) is
such a type, as is any type registered with a schema and without
`context_resource`, `context_func` or `context_uri`. Its resources are
served as before (GET, POST, PUT, DELETE, OPTIONS); only the document the
OPTIONS links to fails. Found adopting scrudful 0.10 (scrud-django 0.14.0), in the demo:
`GET /_hsr/json-schema-list` and `GET /_hsr/json-schema-detail`.

Fix: give such types a JSON-LD context (scrud's own, served like the
collection contexts; a decision on the IRIs, which are part of the API's
semantics), or link no schema for them in the HSR and on their responses
alike (scrudful requires the two to agree). Test: in
`tests/test_options.py`, GET `/_hsr/json-schema-list` and expect 200; it
is a 500 today (the test client re-raises it, `_DataDependentError`,
rather than return the 500).

<a id="detail-post-action-preconditions"></a>
## detail-post-action-preconditions: a POST `@action(detail=True)` that writes the item ignores its `If-Match`

A POST to an item, such as `@action(detail=True, methods=["post"])
@scrudful(...) def rename(self, request, slug): return self.update(request,
slug)`, is not evaluated by anyone: the action's `@scrudful` (as
`scrudful.E007` asks for one) has no validators, the nested `update`'s
wrapper is skipped (scrudful evaluates only the outer of two nested
handlers), and a POST is not one of the locked writes
(`LockedWriteMixin.dispatch`: PUT, PATCH, DELETE), so no row lock is taken
either. `If-Match: "stale"` gets 200 and the write happens. Found by the
review of MR !6 (0.14.0); it is as old as `@action` support, not new in
0.14.0. The list's counterpart is refused since 0.14.0
(`LockedWriteMixin.dispatch`).

Fix: treat a POST to an item carrying `If-Match`, `If-None-Match` or
`If-Unmodified-Since` as a locked write (lock the row first), and refuse a response that is no
error whose preconditions nothing evaluated, as for the list. Meanwhile an
action can give its `@scrudful` the item's validators
(`object_validators=True` with `ScrudfulMeta.etag_func` and
`ScrudfulMeta.last_modified_func`), which scrudful evaluates for a POST,
without the row lock. Test: in `tests/test_generic_views.py`, a
`NoteViewSet` subclass with that `rename` action, POST with `If-Match:
"stale"`, and expect 412 (or `ImproperlyConfigured`) with the note
unchanged; it is a 200 today.

<a id="ui-name-uniqueness-race"></a>
## ui-name-uniqueness-race: concurrent creates can duplicate a UI component or stylesheet name

UI component names are unique site-wide and stylesheet names unique per
context, but the UI types' `prepare_write` hooks (`scrud_django.ui.hooks`)
check that with a query, without a lock or a database constraint, so two
concurrent creates of the same name can both succeed. Resolution is deterministic: the lowest pk wins
(`scrud_django.ui.cascade`), so a duplicate is shadowed, not an error. Suggested
fix: serialize the check as `serialized_policy_save` does for policies, or add a
unique index on a generated name column. Test: two threads creating the same
name; at most one is accepted.

<a id="ui-one-mode-per-resource"></a>
## ui-one-mode-per-resource: a resource renders wholly in view or edit mode

Editors get edit mode for the whole resource, so a view-only component (a
compact sidebar list, say) is still served in edit mode and must be written as an
`edit` component (the demo's `todo-list-compact` is). Why: the mode is decided
once from the PUT decision. A fix (with phase 2's per-field editability, see
[Server-rendered UI](ui.md)) could let a rule request a mode.
Test: a rule that asks for `view` in a scope renders its view component for an
editor.

<a id="ui-412-notice-persists"></a>
## ui-412-notice-persists: the 412 notice stays after the next successful edit

A 412 answers with a notice and a frame that reloads itself; the notice is
outside the reloaded frame, so it stays on the page after the next successful
edit. Suggested fix: give the notice an element that `scrud-ui.js` removes on the
next successful swap. Test: a stale edit, then a good one; the notice is gone.

<a id="ui-sidebar-staleness"></a>
## ui-sidebar-staleness: other frames do not refresh after an edit

An edit swaps only its own frame, so another frame showing the same resource
(the demo sidebar's item count) stays as it was until reloaded. Suggested fix:
have the write's response trigger a refresh of frames with the same
`data-scrud-href` (`HX-Trigger`). Test: edit an item; the sidebar count changes
without a reload.

<a id="ui-absolute-hrefs-host"></a>
## ui-absolute-hrefs-host: collection-envelope hrefs are absolute, so a host alias cannot write to them

A list's envelope gives each resource an absolute `href`, which the collection
frame uses as `hx-put`. With `selfRequestsOnly`, a page served at a different
host alias than the one in the href (`localhost` against `127.0.0.1`) is not
allowed to write to them. Suggested fix: render the path of the href (the
renderer already does this for a created resource). Test: a list fetched at one
host whose envelope names another; the edit form's `hx-put` is a path.

<a id="ui-uri-relative-whitespace"></a>
## ui-uri-relative-whitespace: `scrud:uri` treats `/\t/evil.example` as a relative link

`scrud:uri` links a value that starts with one `/` (and not `//` or `/\`). A
tab or LF after the slash (`/\t/evil.example`, `/\n/evil.example`) passes that
test, but browsers strip tab and LF from URLs, which makes it protocol-relative:
an off-site link. It is not script execution (the scheme is still http(s)).
Suggested fix: refuse a value with ASCII control characters or whitespace in the
first three characters. Test: those values render as text.

<a id="ui-html-shared-etag"></a>
## ui-html-shared-etag: the UI's pages reuse the resource's strong ETag and Last-Modified

The API no longer answers the scrud UI's HTML, so its validators are no longer
shared with it. The UI app's pages (`scrud_django.ui.pages`) still carry the
resource's ETag and `Last-Modified` (a form needs the ETag for its `If-Match`),
though the HTML depends on the stylesheets, components and the viewer's grants
as well as the resource. `Cache-Control: private, no-cache, no-store` keeps
caches from storing a page, but a client that keeps an ETag itself and resends
it (`If-None-Match`) after a component, stylesheet or grant changed still gets
a 304 (`tests/test_ui_http.py::test_html_if_none_match_is_304_with_no_body`)
and keeps showing the old HTML. Suggested fix: a weak ETag for a page derived
from the resource's and the presentation's (and the viewer's decisions), the
strong one kept in the form for `If-Match`. Test: change a component; a
conditional GET of the page with the old validator gets a 200.

<a id="ui-number-precision"></a>
## ui-number-precision: a browser edit rewrites numbers JSON.parse cannot keep

`scrud-ui.js` builds a PUT's body from the content embedded in the frame,
parsed with `JSON.parse`. An integer beyond 2^53 is rounded
(`9007199254740993` becomes `9007199254740992`) and `1.0` becomes `1`, and the
body carries those values for every number in the resource, not only the
edited ones, so any edit (a checkbox) writes them back. Untouched inputs are
skipped, but the embedded content itself is already rounded. Suggested fix:
send only the changed pointers (a JSON Patch or merge on the server), or parse
and serialize the embedded content without going through JavaScript numbers.
Test: a resource with `9007199254740993` and `1.0`; tick a checkbox in the
browser; the stored content keeps both as they were.

<a id="ui-inflight-edit-dropped"></a>
## ui-inflight-edit-dropped: an edit made while a PUT is in flight is lost

A frame PUTs on every `change`. A change (or an array operation, or a save)
made while the frame's previous PUT is still in flight is not sent: htmx would
queue it and drop it when the first response swaps the frame, so `scrud-ui.js`
refuses it and the swapped-in frame says "Your change was not sent ... Make the
change again." It is no longer silent, but the change is still lost and must
be made again. Suggested fix: send it after the first response, built from the
swapped-in frame (its content and ETag) with the user's input re-applied, or
disable the frame's inputs while a request is in flight. Test: in a browser,
tick two checkboxes in quick succession against a slow server; both are saved
(today the second gets the notice).

<a id="ui-typeterm-invariants"></a>
## ui-typeterm-invariants: UI types state their invariants in docstrings, not code

`TypeTerm` (`scrud_django/ui/selectors.py`) documents that exactly one of `iri`
and `schema_type` is set, and that `format` and `enum` go only with a
`schema_type`, but nothing enforces it: `TypeTerm(iri="x", schema_type="string")`
builds, and `_term_matches` then reads it as an IRI term. The engine names and
the stored modes are spelled three times (`engines.ENGINE_NAMES`,
`cascade.STORED_MODES`, the `enum`s in `UIComponent-schema.json`), so one can
change without the others. The UI JSON Schemas have no top-level
`additionalProperties: false` (a misspelt `stylesheet` or `scope` key is stored
and silently ignored), and the scope names in a component's `scopes` have no
`pattern`, so a scope the selector grammar cannot name
(`[A-Za-z][A-Za-z0-9_-]*`) is accepted and never matches. Why: the checks
were kept to what rendering needs. Suggested fix: validate in
`TypeTerm.__post_init__` (raise `ValueError`); make the engine and mode names
enums in one module and check the schema documents against them in a test;
add `additionalProperties: false` to both schemas (after checking stored
content for extra keys) and a scope-name `pattern` to `scopes`' values. Test:
`TypeTerm(iri="x", schema_type="string")` and `TypeTerm(iri="x", enum=True)`
raise; a component with `"scopes": {"items": "1bad"}` or an unknown top-level
key is a 400; the schema's `engine` and `mode` enums equal the module's.

<a id="ui-selector-iri-suffix"></a>
## ui-selector-iri-suffix: `ex:Foo[enum]` and `string[format=a:b]` parse as plain IRIs

`parse_selector` takes any last token containing `:` for an IRI before it
looks for a `[format=...]` or `[enum]` suffix. So `ex:Foo[enum]` is the IRI
`http://example.org/todo#Foo[enum]` and `string[format=a:b]` the IRI
`string[format=a:b]`: both are saved without a 400 and never match a node, and
the author is not told why their rule does nothing. Why: the IRI branch was
checked first, and IRIs take no suffix. Suggested fix: check for a bracket
suffix first, and refuse it on an IRI (`SelectorError`: a suffix needs a schema
type), and let a format name contain `:` only if that is intended (else refuse
it). Test: `parse_selector("ex:Foo[enum]", ...)` and
`parse_selector("string[format=a:b]", ...)` raise `SelectorError` (or the
second parses as `string` with format `a:b`), and a stylesheet with either is
a 400.

<a id="ui-number-input-partial"></a>
## ui-number-input-partial: a number input cannot be cleared

A cleared or half-typed number input (the browser reports `1e` as `""`) over a
stored number no longer deletes it: `buildBody` reports it, the PUT is cancelled
and the frame shows "This form could not be saved: invalid field <name>."
What remains:

- The user cannot clear an optional number on purpose, nor write `null` where
  the schema allows it. While the field is empty every edit in that form is
  cancelled with the same notice, because each `change` sends the whole form.
- A half-typed number in the append row is dropped silently (`isEmpty`).
- `buildBody` in the browser receives the real inputs, so
  `field.validity.badInput` is readable there and tells a half-typed number
  from a cleared one (the test stubs lack it). Suggested fix: keep
  `badInput` as an error; for an empty input that is not `badInput`, delete the
  key (the server answers a required one with a 400 and a re-rendered form),
  or write `null` where the schema allows it (embed that as a data attribute
  on the input). Test: a list item with `"count": 3`; clear the field and
  blur; the stored `count` is gone (or `null`), and no later edit is cancelled.

<a id="ui-branches-row-scan"></a>
## ui-branches-row-scan: finding a branch chain's rows scans every branch's

A render reads the stored rows of all UI item kinds in one query, filtered in
SQL to the branches of the rendered chain (`cascade.on_branches`: `branch`
equal to one of them, and for `main` also no `branch` key), so it transfers
and resolves only the chain's rows. But `content` has no index on its `branch`
key, and `main`'s condition (`NOT has_key`) cannot use one, so the database
still evaluates the condition on every row of the item types: the cost of the
query grows with the items on all branches, though far more slowly than when
they were all read.

Fix: an expression index on `content->'branch'` (per database: PostgreSQL and
MySQL 8 support functional indexes, SQLite expression indexes; MariaDB needs a
generated column), or a real `branch` column on resources of the item types,
filled on save. Test: with 1,000 branches of a few items each, `EXPLAIN` the
item query of a render on one of them and assert it uses the index; it does
not today.

<a id="ui-banner-hideable"></a>
## ui-banner-hideable: branch CSS and page components can hide the banner

The branch banner is rendered by the server outside stored components, but it
is part of the page's markup. A CSS item (`.scrud-branch-banner {display:
none}`) can hide it, and so can a custom page component that wraps its `body`
in a hidden element, a `<template>` or an HTML comment (the page is checked for
the banner's presence, not for its visibility). So "no branch can hide it" is
not true: a branch's writers can show its viewers a page that does not say
which branch it is. This is part of the trust in a branch's writers (see
Security in `ui.md`), and the confirmation page, which is a separate page, still
asks before a switch.

Fix: serve the banner in a way CSS from branches cannot reach (a shadow root
or an `!important` rule in an inline `<style>` after the branch CSS), and check
the rendered page for the banner outside `<template>`, comments and hidden
parents. Test: in `tests/test_ui_branch_browse.py`, a branch with a CSS item
hiding `.scrud-branch-banner`, and another whose page component wraps
`{{ body }}` in `<template>`; assert the banner is visible in the rendered
page (a check on the rendered DOM); both fail today.

<a id="ui-prefix-query"></a>
## ui-prefix-query: one query per request outside the API, uncached

`PublishedBranchMiddleware` reads the stored branches (one query) on every
request outside the API's URLs, to learn whether the path is under a prefix.
A mounted request then reads the branch again for some paths (JSON pinned
selections, `choose` outside the render memo). The prefixes change rarely.

Fix: cache the prefix table (name, prefix, context) with invalidation on a
write of a `ui-branches` resource (a signal, and a short timeout for other
processes). Test: a request to a non-API URL runs no query once the table is
cached, and a changed prefix is routed on the next request in every process;
it fails today because every request queries.

<a id="ui-branch-lock-order"></a>
## ui-branch-lock-order: pushes, branch deletes and item writes can lock in different orders

A push locks its source's and target's branch rows and then the item rows it
writes; an item write locks the item row and then records the branch's version
(locking the branch row); a branch delete locks the branch row and then deletes
its items. Two of these running together can take the same locks in opposite
orders, and the database aborts one of them (a deadlock, 500 on PostgreSQL and
MySQL; SQLite serializes writes). Nothing is corrupted: the aborted request
rolls back whole.

Fix: lock the branch rows first, in one order (sorted by name), in every path.
Test: on PostgreSQL, run a push and an item write to its target from two
threads against a barrier, many times, and assert neither request is a 500; it
fails intermittently today.

<a id="ui-version-read-committed"></a>
## ui-version-read-committed: version numbers need READ COMMITTED on MySQL and MariaDB

A branch's next version number is the highest recorded plus one, read under a
lock on the branch's row. That read sees the latest committed version at READ
COMMITTED, which PostgreSQL uses by default, and on SQLite. Django's MySQL
backend (MySQL and MariaDB) also sets READ COMMITTED on its connections, unless
the project sets another `isolation_level` in the database's `OPTIONS`. A
project that sets `"repeatable read"` (the servers' own default) gets a plain
`SELECT` that may read a snapshot taken earlier in the transaction and miss a
version another transaction committed after it, so two versions can get the
same number (the second `UPDATE` of the branch's row is blocked, but the read
is not).

Fix: read the latest number with `select_for_update()` (a locking read sees
the latest committed rows at any isolation level). Test: on MySQL and MariaDB
with `OPTIONS = {"isolation_level": "repeatable read"}`, two transactions each
write an item to the same branch with a barrier between the branch lock and
the version read, and assert the version numbers are distinct; they can be
equal today.

<a id="ui-bulk-delete-versions"></a>
## ui-bulk-delete-versions: a bulk delete records one version per item

`QuerySet.delete()` of many items (an admin action, `discard_branch` aside)
sends one `post_delete` per item, and each records a branch version, so
deleting N items of `main` records N versions and reads the items N times
(quadratic work). The versions are all valid, but history is noisy.

Fix: wrap bulk deletes in `batched_versions()` (one version per branch).
Test: delete 50 items of `main` with `Resource.objects.filter(...).delete()`
and assert one version and a bounded number of queries; it records 50 today.

<a id="ui-discard-cross-context"></a>
## ui-discard-cross-context: deleting a published branch deletes stylesheets in other contexts without a grant there

On a published branch a stylesheet that applies to a context `X` is authorized
in `X`, so writing or deleting it directly needs a grant in `X`. Deleting the
branch (`discard_branch`) deletes its own items, those stylesheets included,
needing only DELETE on the branch in its context. A user who may delete the
branch can so remove a stylesheet they could not delete one by one.

Fix: check, for each such item, the grant a direct delete would need
(`may_act_in_context`), as a push does, before deleting the branch, and refuse
(403) otherwise. Test: a user with DELETE on branch `p` (in context `""`) and
none in `acme`; a stylesheet on `p` that applies to `acme`; assert the branch
DELETE is refused and the stylesheet remains; it is deleted today.

<a id="ui-conflict-key-mismatch"></a>
## ui-conflict-key-mismatch: pull and push key a stylesheet differently when it has no `applies_to`

`conflicts()` (the pull's conflict list) keys each source row on the target's
chain (`item_key(kind, content, chain[0])`), while `apply_push` keys it on the
source branch. A stylesheet stored without `applies_to` (a raw save or
`ResourceRegistration`, which skip validation) gets its `applies_to` from the
branch it is read on: on a published branch from its `rbac_context`, on a
working branch `""`. So a pull may list a conflict that the push does not find,
or the reverse.

Fix: key the source rows on the source branch in both, or store `applies_to`
on every stylesheet. Test: store a stylesheet override with no `applies_to`
and an `rbac_context` other than its working branch's, on a working branch
over a published one whose parent has changed that stylesheet; assert that the
conflict list of a pull and the 409 of a push name the same items. They
differ today.

<a id="ui-confirm-token-in-urls"></a>
## ui-confirm-token-in-urls: the confirmation token travels in URLs

A confirmed branch link carries `ui-branch-confirm=<token>` in its query
string, so it can appear in browser history, server logs and a same-origin
`Referer`. The token is bound to the selection and the viewer's CSRF secret,
not to the prefix, and lasts as long as the CSRF secret. It cannot be used by
another viewer, but it can be replayed by the same viewer's browser, which is
the point; a stolen log line is not enough without the viewer's cookie.

Fix: make the token short-lived and bound to the prefix, or confirm with a
POST. Test: a token for one prefix is refused at another, and an old one is
refused after its lifetime; both are accepted today.

<a id="ui-version-304-after-grant-change"></a>
## ui-version-304-after-grant-change: a filtered version can answer 304 after a grant change

A version is read per requester (items the reader may not read are left out)
and its ETag follows what the reader gets. A client that revalidates with
`If-Modified-Since` only, after its grants changed, can get a 304 for a
representation that would now differ.

Fix: derive `Last-Modified` for a filtered version from the grants too, or
omit it when items were filtered. Test: read a version as a user who lacks one
item's read grant, grant it, then GET with `If-Modified-Since` of the earlier
response and assert 200; it is 304 today.

<a id="mysql-sort-buffer"></a>
## mysql-sort-buffer: reads outside the UI and the paginated list can still sort large content on MySQL

MySQL sorts a result with every column it selects, and a row whose JSON
`content` is larger than `sort_buffer_size` (256 KB by default) fails the sort
with error 1038, "Out of sort memory". `Resource.Meta.ordering` is `["id"]`, so
an unordered queryset sorts too. The UI's reads (rendering, CSS files, item
lists, versions, pull, push, restore, branch deletion) and the resource list's
page (`StandardResultsSetPagination` and the core's `core.lists.page_of`,
which on MySQL page among the keys and read the page's rows by key,
`core.lists.rows_by_keys`) no longer sort content (`scrud_django.rows`;
`tests/test_ui_branch_large_rows.py`, `tests/test_core_lists.py`). Other
reads still use the default ordering: a list view without a paginator, the Django admin's resource
changelist, and code of a project that reads `Resource` rows itself.

Fix: drop the default ordering (`order_by()`) where those read content, or
document a minimum `sort_buffer_size` for MySQL. Test: store a resource whose
content is over 256 KB on `mysql:8.4` with the default configuration and open
the admin's resource changelist; expect error 1038 if it sorts the content
(not yet checked).

<a id="ui-version-storage-growth"></a>
## ui-version-storage-growth: every item write stores a full copy of its branch's items

A version holds all of its branch's own items, not the change, and every write
of an item records one. `main` owns every item written before branches and
every live item, so each edit of any of them stores a full copy of main's
items (and their ETags), and nothing is ever removed: storage grows with the
number of writes times the number of items. Versions are what pinned bases,
branching points, conflict checks and restores read, so they cannot simply be
dropped.

Fix: a retention policy that keeps the versions some branch's branching point,
a push's `result` or a recent window names and deletes the rest (or prunes
their `items`), or versions stored as changes from the previous one. Test:
with 50 items on main, edit one of them 100 times, and assert the stored size
of main's versions stays under a bound; it grows to 100 full copies today.

<a id="ui-stale-proposed-push"></a>
## ui-stale-proposed-push: a proposed push applies to a later branch of the same name

A push names its source and target by name. A push left `proposed` (for
example waiting for approval under a workflow policy) whose source branch is
then deleted, and another branch created under the same name, applies the new
branch's overrides when it is moved to `applied`: whoever approved it approved
other changes. Applying still checks the applier's grants on every item, so it
writes nothing they could not write directly.

Fix: record the source's identity (its pk, or its version when proposed) in
the push and refuse to apply when it changed, or refuse (or cancel) the
proposed pushes naming a branch when it is deleted. Test: propose a push from
`wip`, delete `wip`, create `wip` again with other overrides, move the push to
`applied`, and assert it is refused; it applies the new overrides today.

<a id="ui-css-unconfirmed-pinned"></a>
## ui-css-unconfirmed-pinned: a pinned view by parameter links CSS its files do not serve

A page opened with `?ui-branch=W@pinned` while the prefix's cookie already
holds `W` is not asked to confirm (it is the same branch), and renders `W`
pinned at its branching point, linking the pinned CSS items' URLs. The browser
fetches those CSS files with the cookie but not the parameter, so the CSS view
chooses `W` live, and a CSS item changed since the branching point is not
found there: the page shows without it (a 404 for the file). The banner's own
pinned toggle confirms the switch and sets the cookie to `W@pinned`, so it is
not affected.

Fix: have the CSS links carry the page's selection (a parameter the CSS view
reads), or treat a selection that differs from the cookie only by `@pinned` as
one that asks to confirm. Test: with the cookie set to `W`, change a CSS item of
`W`'s parent after `W`'s branching point, open `?ui-branch=W@pinned`, fetch
each linked CSS URL with the cookie and assert 200; one is 404 today.

<a id="studio-branch-query-cost"></a>
## studio-branch-query-cost: the studio page and strip read the branch tables again for each part

`type_page` and `strip` (`scrud_django.ui.studio.page`) are not run inside
`request_memo()`, so the branch table, the effective rows and the per-branch
selectability checks are read again by each helper: roughly the number of
branches times the depth of their chains in queries per page view. The studio
is an authoring tool for a few people and the counts are small, so it is
slow only with many branches.

Fix: wrap the two views in `request_memo()` (the rules memo is keyed without the
selection, so never render two branches in one `rules_memo`). Test: in
`tests/test_studio_page.py`, count queries of `GET studio/types/<slug>/` with
three chained branches and assert that adding a branch adds no more than a
constant number of queries; it grows with the branch count today.

<a id="studio-own-item-existence"></a>
## studio-own-item-existence: a studio save can reveal whether a branch has an override

`writes.own_item` finds the branch's own row of an item with a system read
(the write database, so that an item just written is seen) before the write is
dispatched. A user who may `GET` the working branch but may not read its items
therefore learns from `save-item`'s answer whether an override exists: with
one the save is a `PUT` of it, without one a `POST`, and which of 428 and 403
comes first can differ between the two, where the resource view alone would
answer alike. It reveals an item's existence and name only, never its
content, and only to someone already allowed to select the branch.
(`revert-item` no longer does: it answers an own row the user may not read as
a missing one, 404, before anything is dispatched; see
`test_revert_reveals_no_row_the_user_may_not_read`.)

Fix: in `save_item`, treat an own row the user may not read as none, or
answer as the view does when not, before choosing `POST` or `PUT`. Test: in
`tests/test_studio_writes.py`, as a user with `GET` on the branch and none on its
item types, `save-item` (no `If-Match`) of an item the branch overrides and of
one it does not must answer the same status.

<a id="studio-replica-lag"></a>
## studio-replica-lag: the answer of new-component reads `wins` and `explanation` from the read database

After `new-component` commits on the write database, it renders the node again
to say whether the new rule `wins` and to give the `explanation`. That read goes
through the read database (`using_selection` and the cascade's own readers), so
with a lagging replica the answer can say `wins: false`, or omit the new rule,
for a rule that was just written. The write itself is right.

Fix: run the post-commit read on the write database (`write_db()`), as
`own_item` does. Test: in `tests/test_studio_new_component.py`, with the read
alias routed to a database that does not see the write (the suite's replica
setup), assert `wins` is true for a rule that wins; it fails today.

<a id="studio-sample-infinite-minimum"></a>
## studio-sample-infinite-minimum: a schema with an infinite `minimum` breaks the sample

`sample_for` (`scrud_django.ui.studio.sample`) rounds an integer `minimum` up
with `math.ceil`, which raises `OverflowError` on `Infinity` and `ValueError`
on `NaN`, though the function is documented never to raise. A stored schema
that compiles with such a `minimum` (JSON allows the Python parser to read
`Infinity`) makes `sample` and `preview` answer 500 for the type.

Fix: use the minimum only when `math.isfinite` holds, else `0`. Test: in
`tests/test_studio_sample.py`, `sample_for({"type": "integer", "minimum":
float("inf")})` and the same with `float("nan")` must return an integer; both
raise today.

<a id="rules-memo-render-state-key"></a>
## rules-memo-render-state-key: the rules memo is not keyed by the render state

`cascade._memo` (`rules_memo`) keeps a request's effective rules and stored
components keyed by contexts and linked stylesheets only, not by the render
state they were read in: the selected branch, safe mode and live-preview
drafts. Today every caller sets that state before it opens the memo (an embed
opens a memo of its own, the live preview sets its drafts first), so the
ordering is load-bearing: a memo opened first would serve rules read without
the drafts, or outside safe mode. Key the memo by `(selection, safe mode,
drafts)`, or refuse a change of that state inside it. Test: in
`tests/test_ui_cascade.py`, inside one `rules_memo()`, read `effective_rules`
for `[""]` with a stored stylesheet on main, then read it again inside
`using_safe_mode()`; the second read should not include the stored
stylesheet's rules, and does today.

<a id="push-write-invariants"></a>
## push-write-invariants: a push's writes and plan do not enforce their own invariants

`sync._Write` takes `method`, `row` and `content` independently, though only
three shapes are valid (`http.PUT`: a row and content; `http.POST`: content
and no row; `http.DELETE`: a row and no content); a `__post_init__` should
check that table. `PushPlan` does not record whether its rows were locked
(`plan_push(..., lock=...)`), so `apply_push` cannot refuse a plan made
without the locks; `refuse_push_between` is called by the push view and the
push preview, not inside `apply_push`, so another caller of `apply_push`
skips it; and the writes that empty the source (`PushPlan.emptied`) carry
the key `()` instead of their item's key. Test: in
`tests/test_ui_branch_push.py`, `_Write("component", UI_COMPONENT_TYPE_URI,
("row",), "http.PUT", branch, row=None, content={...})` should raise
`ValueError`, and `apply_push` given a plan made with `lock=False` should
refuse; both pass silently today.

<a id="rule-index-not-rank-tail"></a>
## rule-index-not-rank-tail: a marked rule is found by the tail of its rank

`render.Mark.matches` finds the live preview's marked rule by `rule.rank[-1]
== index`, which is the rule's index in its stylesheet only because every
rank tuple the cascade builds ends with it; a `Rule.index` field would say
so. Likewise `LiveRequest.mark` stays a dict, checked in `parse_request`
and read again in `_mark`, rather than a parsed type; the drafts a request
names and the drafts accepted for the render share one list; and
`effective.using_drafts` makes no structural check of its drafts (a known
kind, a mapping content, a name). Test: in
`tests/test_studio_live_preview.py`, a rule whose rank does not end with its
index (a cascade change that appends to the rank) should still be the one
marked; and `using_drafts("wip", [Draft("nope", [])])` should raise
`ValueError`, and is accepted today.

<a id="collection-cascade-test-idiom"></a>
## collection-cascade-test-idiom: the collection cascade tests are plain pytest

`tests/test_ui_collection_cascade.py` calls `render_collection` directly in
plain pytest functions (no `@test_context`, no Given/When/Then), like
`tests/test_ui_render.py`, which tests the renderer below HTTP. The test
conventions (CLAUDE.md) describe safetydance tests only. Either convert the
module to the safetydance idiom, or say in CLAUDE.md that unit tests of the
renderer below HTTP may be plain pytest, as these two modules are. Test:
none; a convention to settle.

<a id="studio-safe-links"></a>
## studio-safe-links: the strip's push and version links leave safe mode

On a workbench in safe mode (`?ui-safe=1`), the strip links each push to
`<href>?ui-scope=studio` and each version to
`<href>?ui-scope=studio&ui-mode=view`, without `ui-safe=1`. Following one
from a safe workbench while the studio root's components are broken opens a
page rendered with them (its studio links still offer *Safe mode* again).
The workbench's own requests stay safe (`Scrud-UI-Safe`); only these links do
not. Test: in `tests/test_studio_self_editing.py`, render a workbench with
`?ui-safe=1` and a push and a version in its strip; their links should carry
`ui-safe=1` and do not today.

<a id="studio-editor-drafts"></a>
## studio-editor-drafts: the live preview can lose or miss the editor's unsaved text

`studio:studio` sends the editor's text to the live preview on `keyup` only,
so a paste, cut or drop with the mouse does not update the preview until the
next key. A change of a preview control, and the refresh after a write
(a new rule's 201 included), submit the preview again without the open
editor's draft or the rule editor's mark, so the preview stops showing the
unsaved text. Opening another item, or the same item again after the panes
are fetched again, discards the editor's unsaved text without a warning. And
the draft errors under the editor can still show the previous item's after a
new one opens. Test: in `tests/test_studio_layer_client.py` (node), fire an
`input` event without a `keyup` in the code editor and assert a preview
submit with the draft; change a control with a draft open and assert the
submitted request still has it.

<a id="studio-stylesheet-errors-unshown"></a>
## studio-stylesheet-errors-unshown: some refused fields of a stylesheet show no message

The rule editor renders a refused save's messages beside `applies_to`,
`order` and a rule's `select` and `component`, but not those at `/name`,
`/prefixes/<key>` or `/rules/<i>` itself (a whole rule refused): their nodes
are marked rendered, so the editor's top-level error list skips them, and the
author sees the re-render with no reason. Test: in
`tests/test_studio_rule_editor.py`, PUT the editor's frame with a prefix the
server refuses and assert the message is in the re-render; it is not today.

<a id="studio-rule-editor-preview"></a>
## studio-rule-editor-preview: the rule editor's preview is wrong after editing `applies_to`, and marks nothing on legacy stylesheets

A draft of a stylesheet whose `applies_to` the author changed is previewed as
a second stylesheet beside the stored one, while its save replaces the stored
one (and the open item then names a key that no longer exists). A stylesheet
stored without an `applies_to` field never shows match markers: the mark is
sent with `applies_to` `""`, which does not find it. Test: in
`tests/test_studio_live_preview.py`, preview a stylesheet draft with a changed
`applies_to` and assert the stored rules no longer apply; and mark a rule of a
stylesheet stored without `applies_to` and assert marked nodes.

<a id="studio-new-rule-double-post"></a>
## studio-new-rule-double-post: "New rule for this node" can be created twice

The inspector's Create button is not disabled while its `POST` is in flight,
so a double click creates two components and two rules. Test: in
`tests/test_studio_layer_client.py` (node), click Create twice before the
first answer and assert one request.

<a id="studio-choose-type-stale-preview"></a>
## studio-choose-type-stale-preview: "Choose a type" leaves the old preview

Choosing the type picker's empty option clears `type` from the URL state, but
the previous preview stays in the frame and its clicks are ignored without a
word. Test: in `tests/test_studio_layer_client.py` (node), choose the empty
type after a preview and assert the frame is cleared or a hint is shown.

<a id="studio-strip-refresh-failure"></a>
## studio-strip-refresh-failure: a failed strip refresh stops the preview silently

When fetching the strip again is answered with an error that `scrud-ui.js`
lets htmx swap in (400, 403, 409, 412, 428), the answer replaces the strip,
which removes `[data-studio-endpoints]`; `submitPreview` then returns `false`
and the preview, the explanation and the new rule stop working with no notice
until the page is reloaded. Test: in `tests/test_studio_layer_client.py`
(node), answer the strip's refresh with a 403 and assert the endpoints are
kept (or a notice shown) and the next `submitPreview` sends.

<a id="studio-push-review-layers-branch"></a>
## studio-push-review-layers-branch: the push review shows `branch @layers` before a create over a packaged item

A push that creates the target's row of an item a packaged layer provides
(an override of `studio:rule-row` pushed from `studio-wip` into `studio`, in
the acceptance run) lists the layer's item as the change's `before`, and
`studio:push-preview` shows its fields as they are, `branch` `@layers`
included: an internal name the author never chose, where the review's
"Before" should say the item is packaged. Test: in
`tests/test_studio_promote.py`, render the review (scope
`studio studio-push`) of a push that overrides a layer item and assert its
"Before" says packaged and does not show `@layers`.

<a id="studio-client-notice-unstyled"></a>
## studio-client-notice-unstyled: client notices are unstyled in the studio

The studio's CSS item `studio:studio` styles the workbench's own notice
(`.studio-notice`) but not the runtime's client notices
(`.scrud-client-notice`: "Your change was not saved ...", "Your change was
not sent ...", "This action is misconfigured."), which `scrud-ui.js` puts at
the top of a frame, so in the editors they read as plain text above the form
(seen in the acceptance run's step 9). Test: in `tests/test_studio_layer.py`,
assert the layer's CSS has a rule for `.studio .scrud-client-notice` (or
`[data-studio] .scrud-notice`).

<a id="studio-promote-stale-review"></a>
## studio-promote-stale-review: a stale push review can enable Apply for a moment

Opening, closing and opening a promote panel again sends two review requests;
the first answer, if it arrives last, can turn Apply on from a stale review.
The server still refuses a push with a conflict (409), so nothing wrong is
written. Test: in `tests/test_studio_layer_client.py` (node), answer the
second review with a conflict and then the first without one, and assert
Apply stays off.

<a id="studio-refused-push-state"></a>
## studio-refused-push-state: a refused push shows the state it was refused

A push page whose move to `applied` is refused (a workflow policy, a
conflict) re-renders the submitted body, so the state input reads `applied`
beside the refusal, although the push is still `proposed`. Test: in
`tests/test_studio_promote.py`, refuse the move with a policy and assert the
re-render's state is the stored one, or is marked as not saved.

<a id="studio-after-push-inspector"></a>
## studio-after-push-inspector: after "Preview after push" the inspector explains T, not the target

"Preview after push" shows the target branch in the preview, but a click in it
is explained for T (and "New rule for this node" would create on T), which is
wrong when the target's presentation differs. Test: in
`tests/test_studio_layer_client.py` (node), preview after push and click a
node; the explanation request should name the target with `after_push`, or
the inspector should say it cannot explain that preview.

<a id="studio-remove-prefix-submitted"></a>
## studio-remove-prefix-submitted: "Remove the prefix" in a refused re-render saves the other submitted edits

When a publisher's save of a working branch's settings is refused for its
prefix, the re-render is built from the submitted body, and so is its "Remove
the prefix" button: pressing it saves the other fields as they were
submitted, not as stored. Test: in
`tests/test_studio_rollback_presentations.py`, refuse a save that changed the
label and the prefix, press "Remove the prefix" from the re-render, and
assert the stored label is unchanged.

<a id="ui-page-fallback-comment"></a>
## ui-page-fallback-comment: the page fallback names the banner when the studio links are missing

A page component that leaves out the studio links (and not the banner or the
safe mode notice) is replaced by the built-in page after the comment and log
`page component "x" leaves out the branch banner or the safe mode notice`,
which names the wrong chrome. Test: in `tests/test_studio_layer.py`
(`test_studio_links_required_in_page`), assert a comment that names the
studio links.

<a id="studio-inspector-stuck"></a>
## studio-inspector-stuck: the inspector can be left "Explaining..." or invite a second Create

The inspector's `send` (`studio:inspector`) reads a response's body with
`response.text()` and has no handler for that promise failing, nor for an
exception in what renders the answer. A connection dropped in the middle of
the body, or a render that throws on an odd answer, leaves the explanation
at "Explaining..." or the form at "Loading the options..." with no message.
And a 201 whose body does not parse as JSON is shown under the form as "The
answer could not be read.", like a refusal, though the rule was made:
pressing Create again makes a second component. Test: in
`tests/test_studio_layer_client.py`, answer an explain with a response
whose `text()` rejects, and assert the inspector says the request failed;
answer a Create with a 201 whose body is not JSON, and assert the form
says the rule was made (and the panes are fetched again), not a failure.

<a id="ui-load-error-request-lock"></a>
## ui-load-error-request-lock: after `htmx:onLoadError` a frame's later edits are queued and never sent

When handling a response throws, htmx 2.0.4 fires `htmx:onLoadError` and
does not end the element's request lock (no `endRequestLock`). `scrud-ui.js`
stops counting the frame as in flight then (it settles on
`htmx:onLoadError`), but htmx itself still sees a request in flight on that
element: its later requests are queued behind one that never ends, and so
never sent, with no notice. This pairs with
[ui-inflight-test-real-htmx](#ui-inflight-test-real-htmx): only the
vendored htmx shows it. Test: with the vendored htmx in a real DOM (jsdom,
or the browser acceptance run), make a frame's save answer with markup whose
swap throws, then change a field of the frame; assert a PUT is sent (or a
notice says it was not).

<a id="studio-link-unreadable-root"></a>
## studio-link-unreadable-root: the Studio link shows the studio root to viewers who can't read it

`studio.links.studio_href` builds the *Studio* link from
`SCRUD_UI_STUDIO_BRANCH` without checking that the viewer may GET that
branch: every viewer of a UI type's page gets a link that names the studio
root's primary key under its prefix, and for one who may not read it the
link is dead (a 404). Test: in `tests/test_studio_layer.py`, render a UI
type's page for a user who may GET the page but not the studio root; assert
there is no *Studio* link (or that it says the user can't open it).

<a id="studio-api-url-edge-tests"></a>
## studio-api-url-edge-tests: `api_url`, `in_mount` and `safe_href` edge cases are untested

`embed.api_url` refuses a slug that is not a string or is empty, one with no
such route, one whose route is not under the script prefix, one that does
not resolve (`Resolver404`), and one whose route is not that type's resource
view; a computed type has only a detail route. The tests cover the common
cases only: none passes a non-string or empty slug, asks a computed type's
list (no key), uses a key that needs percent-encoding, or runs under a
non-default script prefix. `in_mount` (outside a mount, a path outside the
API, an absolute URL) and `studio.links.safe_href` (a query with repeated or
encoded parameters, an existing `ui-safe`) are likewise only tested on
their plain path. Test: in `tests/test_studio_layer.py`, call each with
those inputs (`api_url(7)`, `api_url("")`, a computed type with no key,
`api_url("todo-lists", "a/b c")`, under `set_script_prefix("/app/")`) and
assert the `ValueError`s and the exact paths.

<a id="studio-endpoints-all-or-none"></a>
## studio-endpoints-all-or-none: the strip's `endpoints` is null when any one of them does not reverse

`studio.computed._endpoints` reverses the five bootstrap studio endpoints in
one `try`: a `NoReverseMatch` for any one of them (a project that includes
some of the studio's URLs, or renamed one) makes the whole map `null`, so
the workbench loses the live preview and the inspector though most of them
exist. It is documented (docs/ui.md, the status's `endpoints`). Test: in
`tests/test_studio_computed.py`, with a URLconf that includes the studio's
URLs without `new-component`, read the status; it answers
`"endpoints": null` today, where the others (and `null` for the missing one)
would keep the preview working.

<a id="studio-beneath-chain-error"></a>
## studio-beneath-chain-error: an own row's Delete says nothing is inherited when the parent can't be read

`studio.computed._beneath` reads what deleting an own row reverts to from
the parent's state (`parent_state`). When that read fails (a broken chain, a
missing pinned snapshot: `BranchChainError`), it now logs a warning, but the
entries still get `reverts_to: null`, so the editor's Delete asks "The
branch has no inherited version of it" when there may well be one. Test: in
`tests/test_studio_computed.py`
(`test_items_beneath_a_broken_chain_are_logged`), the own row's
`reverts_to` is `null`; it should say that what is beneath is unknown (for
example `"unknown"`), and the workbench's Delete should say so instead of
claiming nothing is inherited.

<a id="studio-workbench-brittle-asserts"></a>
## studio-workbench-brittle-asserts: workbench tests assert whole structures

Some tests in `tests/test_studio_workbench.py` assert exact structures of
the page: the dict of every embed (`data-studio-embed` to tag, source and
scope) and the list of every form in the page. Any new embed or form fails
them though nothing they check changed, which invites loosening them by
hand. Test (a refactor, not a bug): assert each embed and form the test is
about by key, plus a separate assertion that no unexpected write control
appears (`Page.writes()`), so an addition fails only the test that is about
it.

<a id="studio-editor-load-race"></a>
## studio-editor-load-race: an item still loading can land under the next item's header

htmx 2.0.4 queues a second `htmx.ajax` on the same source element (the
editor) with its "last" strategy. When item A is still loading as item B is
opened, A's response swaps into the editor under B's header, replacing
B's "Loading" placeholder; if B's queued GET then fails, `loadFailed`
(`studio:studio`) finds no placeholder, so A's editable frame (which PUTs to
A) stays under B's header. A possible fix: an `htmx:beforeSwap` guard on the
editor that refuses a swap whose `requestConfig.path` is not the current
`data-studio-loading` href. Test: in `tests/test_studio_layer_client.py`,
open A, open B, swap A's frame into the editor (as htmx would deliver the
late answer), then fail B's GET; assert no frame of A is in the editor and
B's error text is.

<a id="studio-new-rule-reopened-duplicate"></a>
## studio-new-rule-reopened-duplicate: a form reopened before its Create answers invites a second Create

Create clicked, the form closed (another node selected), and the same
node's form opened again (restoring the kept template) before the 201
arrives: the success marks only the old form as created. The reopened form
shows the template just created, with "The template you typed for this node
before is back.", counts as unsaved, and invites a duplicate Create. A
possible fix: on success, when the form now shown has the same node key and
its template equals the one sent, mark it created too. Test: in
`tests/test_studio_layer_client.py`, type a template, Create, select another
node, open the first node's form again, then answer the Create with 201;
assert `S.unsaved()` is false and the form does not offer the created
template as unsaved work.

<a id="studio-new-rule-kept-key"></a>
## studio-new-rule-kept-key: kept new-rule templates are keyed by type and pointer only

A template typed in a new rule form that closes is kept by the preview's
type and the node's pointer, not its instance, scope or data context, so a
template typed for `/items/0` of one instance is restored in the form for
`/items/0` of another instance (or another scope or context). Test: in
`tests/test_studio_layer_client.py`, type a template for `/items/0` with
`instance=7`, close the form, change `instance` to 8, open the form for
`/items/0`; assert it has the default template, and that the typed one comes
back with `instance=7` again.

<a id="drf-anyof-list-object-check-only"></a>
## drf-anyof-list-object-check-only: the DRF list and readability ask a `|` option's object check alone

On a DRF view whose permissions compose `IsAuthorized` subclasses with `|`,
the detail route asks each operand's request check before its object check
(DRF's `OR.has_object_permission`), but `scrud_django.filters`
(`meets_object_checks`, `readable_by_object_checks`,
`filter_by_object_checks`) asks the object checks alone. So the list shows
an object that its own detail GET refuses, and a refusal of an object the
requester cannot GET is a 403 rather than a 404. The facade
(`scrud_django.core`) already pairs the two (`request_checks=True`); the DRF
views keep `develop`'s answers until this is decided. Test: in
`tests/test_core_requirements.py`, with a view whose permission is
`RequestRefusingIsAuthorized | ObjectRefusingIsAuthorized`, list json-ld as
a reader in "a" with a resource stored in "a"; the list includes the
resource, and its detail GET answers 403. It should leave the resource out
and answer 404, as the facade does
(`test_anyof_option_refused_at_request_level_is_not_satisfied`).

<a id="core-save-checked-mark-body"></a>
## core-save-checked-mark-body: `save_checked` trusts the workflow mark, not the body

Before ninja phase 3. The workflow check (`validate_write`) marks the
request authorized for one write, `(type IRI, stored pk)`
(`_mark_workflow_authorized`, `core/authz.py`), and `save_checked`'s
post-save check lets a grant conditioned on `scrud_workflow` allow that
one save, consuming the mark. The mark names the write, not the body:
a caller of `save_checked` itself that validates body A and saves body B
of the same resource passes the `scrud_workflow` grants with B. The
facade's `create` and `update` always validate the body they save, so
front ends must write through them (or validate exactly the body their
own `save` writes). Proposal: carry a fingerprint of the validated body
(and its contexts) in the mark and compare it with what `save` wrote, or
make `save_checked` take the body and validate it itself. The
`WorkflowDecision.proposed` that the mark now carries (a snapshot of the
checked content; `core/decisions.py`) is the fingerprint this fix needs.
Test: in
`tests/test_core_writes.py`, with a JSON-LD policy in "a" where a draft is
published by "publish" and a user holding `may_stay_json_ld()` in "a",
`validate_write` a body that stays a draft, then `save_checked` an
`update_locked` save of a body publishing it; assert it is refused and
the row unchanged (today it saves).

**Closed for own models; open for Resource types.** An app's own model's
checked save, `ModelWorkflow.save_checked` (and `ModelWorkflow.write`,
the entry point of a hand-written route, which calls it), refuses a save
that wrote other than what it checked since "feat(workflow):
ModelWorkflow.write/delete for hand-written routes; a mismatched checked
body is refused": `CheckedBodyMismatch` (500, rolled back, nothing sent)
when a field `values` names holds another value in the saved row (compared
as the field stores both, in Python: an aware datetime at another offset or
a decimal at another scale is the same value, and so are a JSON field's `1`,
`1.0` and `true`, `checked-write-json-equality`), or when its transitions from
the stored state are not the ones the check authorized (a field outside
`values` that the policies read). A value the database assigns (a create's
primary key) is not compared. So what is guaranteed is that the checked
values are saved, field by field as the field stores them, and that the
transitions are the authorized ones; not that the saved row is the checked
body (a field outside `values` that no policy reads is not compared).
Before, it sent the recomputed decision and logged a WARNING.
Tested in `tests/test_ninja_own_models.py`
(`test_a_save_writing_other_than_the_checked_values_is_refused`,
`test_a_save_writing_another_checked_value_in_the_same_state_is_refused`,
`test_checked_values_compare_as_the_fields_store_them`) and
`tests/test_versioned_v0.py`. The Resource path, `core.writes`'
`save_checked`, still trusts the mark: its test above still stands.

<a id="core-write-no-recheck"></a>
## core-write-no-recheck: the facade's `create` and `update` take no `recheck`

Before ninja phase 3. `scrud_django.core.writes.create` and `update` take a
`type_iri` but no `recheck`: their post-save check is always
`check_post_save` of the requirement they are given. A DRF view threads a
post-save check of its own (`check_post_save_permissions`, its
`object_for_checks`) through `save_checked(recheck=...)`; a front end that
needs one must call `save_checked` itself, with a `recheck`, after
`validate_write` of exactly the body its `save` writes (see
`core-save-checked-mark-body`). Writing through `create` or `update`
silently drops it. Test: in `tests/test_core_writes.py`, with a post-save
check refusing a resource named as `PostSaveRefusingResourceViewSet.REFUSED`
(`tests/urls.py`), write such a resource through `core.writes.update` given
that check; assert it is refused and the row unchanged (today `update` has
no parameter for it, so the front end cannot ask it there).

<a id="core-viewleaf-list-request-check"></a>
## core-viewleaf-list-request-check: a list's GET drops a wrapped `IsAuthorized` subclass's own request check

On a list's GET, `core.resources.check_request` asks each leaf trusted to ask
the grants as a `GrantsLeaf` of its list type (`_as_list_requirement`),
beside the leaf itself only when its class's `has_permission` is not its
registered base's (`_own_request_check`). The DRF `ViewLeaf` is registered
and has its own `has_permission`, which calls the wrapped `IsAuthorized`'s:
a wrapped subclass with a stricter `has_permission` is replaced by the list
grant, and its refusal is dropped. Latent: the facade is never given a
`ViewLeaf` (the DRF views ask their own permissions, and `requirement_for`
builds `GrantsLeaf`s). Fix before a front end hands the facade a view's
requirement: ask a `ViewLeaf` whose permission's class overrides
`has_permission` beside its list grant. Test: in
`tests/test_core_requirements.py`, `check_request` of a list's GET with a
requirement of a `ViewLeaf` wrapping an `IsAuthorized` subclass whose
`has_permission` refuses, as a user holding the list grant; assert
`AccessDenied` (today it allows).

<a id="ninja-collection-options-drf-defaults"></a>
## ninja-collection-options-drf-defaults: the collection documents' OPTIONS body copies DRF's defaults

The ninja OPTIONS of `collections-json-schema/<slug>/` and
`collections-json-ld/<slug>/` lists DRF's default renderer and parser
classes, and the name and description DRF's `VIEW_NAME_FUNCTION` and
`VIEW_DESCRIPTION_FUNCTION` give those views. A project that sets
`REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"]`, `DEFAULT_PARSER_CLASSES` or
those functions gets a different DRF body than ninja's. The ninja OPTIONS
answers JSON where DRF renders HTML for `text/html` (its 406 for a type it
cannot give is DRF's, `scrud_django.ninja.negotiation`), and is throttled as any ninja operation is by the
API's throttles (scrudful's automatic OPTIONS runs none; `api()` sets none).
Test: with `DEFAULT_PARSER_CLASSES` set to JSON only, OPTIONS
`collections-json-schema/partner-profiles/` on both front ends and compare
the bodies; they differ today.

<a id="ninja-allow-of-entry-refusals"></a>
## ninja-allow-of-entry-refusals: a rewritten OPTIONS is refused unlike DRF on some routes

A CSRF-refused POST or PUT to the collection documents, `services/` and the
computed routes answers alike on both front ends, DRF's `Allow` included
(`tests/test_front_end_parity.py::test_csrf_refusals_answer_alike`). What
remains is an OPTIONS whose `request.method` a middleware rewrote
(`tests.middleware.MethodOverrideMiddleware`, `X-HTTP-Method-Override:
PUT`): ninja refuses it on every route (403, 401 for the anonymous;
scoped-rbac's URL-pattern refusal), but DRF's collection documents and
`services/` refuse nothing (their views are no `AccessControlledAPIView`)
and answer the rewritten method's 405; and on the type routes, where both
refuse it, ninja's refusal lacks the HTTP Schema Resource link and the
`Allow` in `Access-Control-Expose-Headers` that DRF's carries. Test: with
that middleware, OPTIONS `collections-json-schema/partner-profiles/`,
`services/` and `partner-profiles/` with the override on each front end
(the parity harness's `exchange`), and compare; they differ today (405 and
403, and the Links).

<a id="ninja-put-reload"></a>
## ninja-put-reload: a ninja PUT's validators come from the written row, with no second check

After a 2xx PUT, scrudful loads the resource again for its validators and
Links; the ninja operation hands it the row the core wrote
(`routers.WRITTEN_ATTR`) without a second request or object check (the
plan's design). DRF reloads through `get_object()` and drops the validators
if that fails. They answer alike unless a grant changes between the write and
the reload. Test: a PUT whose `scrud_post_save` revokes the writer's read
grant; compare `ETag` and `Link` of the answers on both front ends.

<a id="ninja-user-hook-401-message"></a>
## ninja-user-hook-401-message: a `NINJA_USER` hook's own 401 message is not carried

With `UNIFORM_ERRORS` off for ninja, a `NINJA_USER` hook raising ninja's
`AuthenticationError` is answered with the generic "Authentication
credentials were not provided." rather than the hook's message. Test: a hook
raising `AuthenticationError("expired")`; assert the body names it (it does
not).

<a id="ninja-string-content"></a>
## ninja-string-content: a resource whose content is a `str` is returned as stored

DRF's `to_content` runs `json.loads` on a resource whose content is a
`str`; the ninja retrieve returns `obj.content` as stored. No test resource
has string content. A core representation helper would give both the same
body. Test: save a resource whose `content` is a JSON string and GET it on
both front ends; compare the bodies.

<a id="ninja-private-upstream-use"></a>
## ninja-private-upstream-use: the ninja front end leans on private scrudful and ninja internals

Each is worked around here; none has a public replacement upstream yet.

- `routers.py` uses `scrudful._adapter.set_validator_headers` and
  `scrudful._django` (`aware`, `conditional_response`, `precondition_headers`),
  and `scrudful._hsr.is_preflight` for the OPTIONS answer. There is no
  public conditional rendering for a described (plain) operation with an
  error entity, so `_precondition_response` composes
  `scrudful._django.conditional_response` with scoped-rbac's
  `conditional_problem` and `PROBLEM_LINKS`; and no public preflight test or
  way to keep scrudful's automatic OPTIONS while supplying the whole `Allow`
  (its `allowed=` takes a per-method hook on a loaded object, ruled out by
  R4).
- `scrud_django.drf.auth.AuthenticatorError` answers an error a DRF
  authenticator raises on ninja with scoped-rbac's private
  `scoped_rbac.rest._problem_for` (the problem its DRF handler answers that
  exception with); a public form would replace it. Its test is
  `tests/test_ninja_auth.py::test_the_drf_hook_answers_another_authenticator_error_as_drf`.
- Every URL-level wrapper monkeypatches ninja's private `NinjaAPI._get_urls`:
  `entry.authenticate_first`, `errors.answer_natively_when_off`,
  `negotiation.negotiate_as_drf` and `routers._wrap_patterns` (which feeds
  `vary_on_accept`, `as_drf_api_views`, `method_not_allowed_as_drf`,
  `refuse_the_anonymous` and `as_drf_api_view_function`). It is the largest
  private dependency; its test is `tests/test_ninja_api.py` breaking on a
  ninja upgrade, given the `<1.7.4` pin. `entry.py` uses
  `scrudful._django.precondition_headers` and `scrudful._hsr.is_preflight`,
  and `services.py` and `negotiation.py` use `scrudful._hsr.is_preflight`;
  `negotiation.py` calls `entry._hsr_link_of` and `entry._described_as`, and
  `computed.py` and `services.py` import `routers`' private
  `_noting_serving_api`, `_resource_type`, `_serving_api`, `_wrap_patterns`
  and `_no_content`: all private across modules.
- A ninja handler has no handle on its API, so `_noting_serving_api` finds it
  through `inspect.unwrap(run).__self__.api` (scrudful has a private
  `_SERVING_API`), which holds only while every view decorator before it uses
  `functools.wraps`; `entry` does the same.
- `entry._hsr_link_of` takes the HTTP Schema Resource link from scrudful's 405
  to a copy of the request with an unserved method (`TRACE`), as there is no
  public lookup for a path's link. An unguarded call could turn a
  misconfigured path into a 500; a `try`/`except` falling back to no link
  would stop that.
- scrudful names ninja's HSR routes `scrudful_hsr_<n>_<template>_<m>` (with
  counters), so nothing can `reverse()` them; `tests.front_ends.hsr_url`
  derives the URL from the path template and breaks if the naming changes.
- scrudful's DRF HSR cache (`_HSRS`) is cleared only on `setting_changed`, and
  so is its ninja one: neither follows a change of `ROOT_URLCONF` made by
  pytest-django's `urls` mark (which sends no signal), so a test can be served
  an HSR built under another URLconf. `tests/test_front_end_parity.py` wraps each test in `override_settings` to
  send the signal.

- `errors.building_with_uniform_errors_on` swaps scoped-rbac's cached
  settings: it sets the private `scoped_rbac.conf.RESOLVED_SETTINGS` to a
  `conf.Settings` (private) built from `Settings.sources` plus
  `{"UNIFORM_ERRORS": True}`, and restores it afterwards, around
  `install_error_handlers` (`errors.install`) and `scoped_rbac_router()`
  (`api()`). It assumes both read `UNIFORM_ERRORS` only through
  `conf.scoped_rbac_settings()` (`problems.uniform_errors`). The swap is a
  new `Settings` object, so scoped-rbac's derived caches (the policy-check
  cache of `scoped_rbac.models`, keyed by the settings object) are rebuilt
  after it, and a request another thread serves meanwhile reads uniform
  errors on. If it stops working, `tests/test_ninja_uniform_off.py` fails
  (the API built with uniform errors off answers ninja's own or scrudful's
  bodies). The upstream fix to propose: `install_error_handlers` installs
  the full handler set and every handler, and `crud_router` and `router()`,
  read `UNIFORM_ERRORS` per request.

Test: for each, one that fails when upstream renames or removes the helper:
`tests/test_ninja_api.py` and `tests/test_front_end_parity.py` already break
on import or on the first request when a helper goes. For the cache, a test that switches
`ROOT_URLCONF` with the `urls` mark and asserts the second HSR's links; it is
served stale today.

<a id="ninja-role-validation-native"></a>
## ninja-role-validation-native: a role body failing validation is a problem on ninja with uniform errors off

With `SCOPED_RBAC["UNIFORM_ERRORS"]` off for the request, DRF answers a role
or role assignment body failing validation with its serializer's field
errors (`{"definition":["Not a JSON object."]}`, `{"non_field_errors":
["Invalid data. Expected a dictionary, but got list."]}`), but ninja keeps
scoped-rbac's 400 validation problem (`"errors": {"definition": [{"code":
"invalid", ...}]}`, `application/problem+json`):
`errors.answer_natively_when_off` leaves a validation problem as it is,
since it does not keep the native field errors, and their wording is DRF's
serializer's, not scoped-rbac's. It holds whenever the API was built
(found for roles; role assignments go through the same `crud_router` and
handler).
Test: on `tests.parity_urls` (or `tests.ninja_off_urls`), with uniform errors
off, a superuser's `PUT roles/<pk>/` with `If-Match` of the role's ETag and
`{"definition": 5}`, and `[1]`, and `POST roles/` with `{"definition": 5}`;
assert the two front ends answer alike (they differ today).

Owner's decision (2026-11-13): keep ninja's answer. A validation problem
(`application/problem+json`, RFC 9457) is the body ninja gives with uniform
errors on or off; nothing is proposed upstream. The difference stays
documented (the README, the 0.16.0 release notes).

<a id="ninja-openapi-head-operation-id"></a>
## ninja-openapi-head-operation-id: a GET-and-HEAD operation is described twice under one `operationId`

With `docs_url=`/`openapi_url=` turned on, every scrud operation has an id
of its own (`<slug>_list`, `<slug>_retrieve`, ...), and ninja prints no
duplicate warning. But ninja describes one operation serving GET and HEAD
(the lists, items, computed and collection routes, and scoped-rbac's role
routes) under both methods of its path with that one id, which OpenAPI asks
to be unique per method. Splitting GET and HEAD into two operations would
change how scrudful serves them, and scoped-rbac's routes are upstream.
Each API version's OpenAPI document (`api(label=..., docs_url=...,
openapi_url=...)`) has the same repeat, within the version (the README's
"OpenAPI per version" says so); ids repeating across versions are
expected, each document being its own.
Test: build `api(docs_url="/docs", openapi_url="/openapi.json")`, collect
every `operationId` of `get_openapi_schema()["paths"]` per path and method,
and assert none repeats (`partner-profiles_list` repeats today); the same
for `tests.versioned_urls`' `V1` and `V2`.

<a id="scoped-rbac-list-iri"></a>
## scoped-rbac-list-iri: proposal, a `list_iri=` parameter

Proposal for django-scoped-rbac (spec §3.5 item 1): `list_check` and
`authorized_list` take `list_iri=` (default `"<iri>/list"`), and
`crud_router` passes it through. scrud's list is granted on the type's list
IRI and filtered by a resource's stored contexts, which scoped-rbac's own
list check does not know; without it scrud cannot use `crud_router`'s list; the
ninja list is a described GET over `core.lists` (R1 of `ninja-3a-rulings`). Test (upstream): `crud_router(..., list_iri="x/list")`; a user
granted `x/list` lists, one granted only `<iri>/list` gets 403.

<a id="scoped-rbac-crud-router-checks"></a>
## scoped-rbac-crud-router-checks: proposal, extra checks on `crud_router` and the blocks

Proposal (spec §3.5 item 2): `crud_router(..., checks=[...])` and the building
blocks take extra item and write checks, called in the same transaction in a
documented order (after the request check, before the save). scrud's
workflow check, body checks and every-context policy check are such checks;
today the ninja routers are hand-written to place them. Test (upstream): a
check that raises refuses a PUT before the save and rolls the write back.

<a id="scoped-rbac-options-denials"></a>
## scoped-rbac-options-denials: proposal, a public `_options_denials`

Proposal (spec §3.5 item 3): make `_options_denials` public, so wrapped
`before`/`load` hooks answer scrudful's OPTIONS copies correctly (an
`AccessError` on a copy must become Django's `PermissionDenied`, which drops
the method from `Allow`, or `Http404`). scrud keeps a five-line equivalent,
`routers._options_denials`, for its own hooks. Test (upstream): a custom
`load` raising `AccessDenied` on an OPTIONS copy drops its method from
`Allow` instead of failing the OPTIONS.

<a id="scoped-rbac-ninja-docs-pin"></a>
## scoped-rbac-ninja-docs-pin: `docs/ninja.rst` states a stale ninja pin

Proposal (spec §3.5 item 4): the page still says ninja 1.7.0 and 1.7.1 and
`<1.8`, where the package pins `>=1.7,<1.7.4`. Test (upstream): a docs test
comparing the page's range with the package metadata's.

<a id="scoped-rbac-ninja-auth-digest"></a>
## scoped-rbac-ninja-auth-digest: the auth-loop digest knows only ninja 1.7.0 and 1.7.1

scoped-rbac copies ninja's `_run_authentication` to record which
authenticator succeeded, guarded by a source digest of ninja 1.7.0 and
1.7.1. On 1.7.2 and 1.7.3 (inside the pin) it logs a warning once and
CSRF-checks every unsafe request of a session user, header credentials
included. It fails closed, but a bearer-token or API-key client that is
exempt on 1.7.0 and 1.7.1 is refused a write with 403 "CSRF Failed". Test
(upstream, on ninja 1.7.2): a PUT with `Authorization: Bearer ...` and no CSRF
token from a `NINJA_USER` hook returning a non-session user; assert it is
allowed (it is refused today).

<a id="ninja-drf-authenticators"></a>
## ninja-drf-authenticators: ninja does not run DRF's authentication classes

Ninja authenticates as spec §3.2 has it: scoped-rbac's `resolve_user`, which
takes the `SCOPED_RBAC["NINJA_USER"]` hook's user, else `request.auth`, else
the session's. It does not read DRF's `DEFAULT_AUTHENTICATION_CLASSES`, so a
Basic or token client of a DRF project is the anonymous user on ninja (a
hidden item is a 404/401, `services/` lists the anonymous user's grants)
until the project writes a `NINJA_USER` hook (the README has one for Basic).
`api()` forbids `auth=`, so ninja's own `HttpBasicAuth` is not an option
either. Spec §3.3 does not say so: that omission is for the owner to settle
in the spec (the spec document is not edited here). Making ninja run DRF's
authenticators would tie it to DRF just as part C moves DRF into an extra;
the option is an optional hook scrud provides that runs DRF's authenticators
(for a project that has DRF installed), to be decided with part C.
Test: `tests/test_ninja_auth.py` pins today's answers (Basic alone is
anonymous; the hook maps it); the hook would add a case where DRF's Basic
authentication alone gives the item GET a 200 on ninja.

Owner's decision (2026-11-13): keep `resolve_user` as it is for now; revisit
with part C.

Part C (owner, 2026-11-17): scrud ships the opt-in hook,
`scrud_django.drf.auth.drf_user` (`SCOPED_RBAC["NINJA_USER"]`), which runs
DRF's `DEFAULT_AUTHENTICATION_CLASSES` (or `SCRUD_DRF_AUTHENTICATION`);
`tests/test_ninja_auth.py` compares its answers with the DRF route's (Basic,
token, refused credentials, a session write without CSRF, the anonymous).
Without the hook, ninja still reads no DRF authenticator.

<a id="ninja-renderer-settings"></a>
## ninja-renderer-settings: ninja negotiates with DRF's default renderers whatever the project sets

The ninja routes offer the media types of DRF's default renderers
(`JSONRenderer`, `BrowsableAPIRenderer`), plus the documents' and
`scrud_django.ui`'s (`scrud_django.ninja.negotiation`), and do not read
`REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"]`. A project that removes the
browsable API (as production settings often do) gets DRF's 406 for
`Accept: text/html` on its DRF routes and JSON on ninja; one that adds a
renderer (YAML) gets it on DRF and a 406 on ninja. `Accept:
application/json` and `*/*` answer alike either way. Not read on purpose:
part C makes DRF an optional extra, and ninja never renders a DRF renderer's
output (it answers JSON where DRF would render HTML). Part C may give ninja
its own set (JSON and the documents, a 406 for `text/html`).
Test: with `DEFAULT_RENDERER_CLASSES` set to `JSONRenderer` only, GET an item
with `Accept: text/html` on both front ends; DRF is a 406, ninja a 200.

<a id="scoped-rbac-ninja-user-hook-csrf-doc"></a>
## scoped-rbac-ninja-user-hook-csrf-doc: the `ninja_user_hook` docstring says a hook's user skips the CSRF check

scoped-rbac's `conf.ninja_user_hook` docstring says a user a `NINJA_USER` hook
gives skips the CSRF check. That is not true for the session's user: a hook
that returns the request's session user (as the README's Basic hook does for a
request with no Basic header) is CSRF-checked on an unsafe method, and so is a
request with a session cookie whose Basic credentials resolve to that same
user. Only a hook's user who is not the session's authenticated user skips it.
This is an upstream docs proposal (scoped-rbac is not edited here); the README
states the behaviour. Test: `tests/test_ninja_auth.py` (the session-user cases).

<a id="ninja-atomic-requests-rollback"></a>
## ninja-atomic-requests-rollback: ninja's error handlers do not mark an `ATOMIC_REQUESTS` transaction for rollback

DRF's `exception_handler` calls `set_rollback()` for every error it
answers, so under `ATOMIC_REQUESTS=True` a request that wrote and then
answered a handled error is rolled back. Ninja's handlers
(the handler `errors.install` adds, `scrud_error`, and scoped-rbac's
upstream) do not, so such a request commits on ninja. It is not reachable through
scrud's routes (no route writes outside `save_checked`'s atomic block and
then answers a handled error; `entry` rolls back a PUT, PATCH, DELETE and a
conditional POST itself), but an app's own route can. Fix: call
`django.db.transaction.set_rollback(True)` for each atomic database in
`scrud_error`, or document the divergence for app routers. Test: an app
route behind `entry` that writes a row and raises a handled error under
`ATOMIC_REQUESTS=True`; the row should not exist.

<a id="ninja-entry-write-db"></a>
## ninja-entry-write-db: `entry` always writes on scrud's write database

`entry` opens its write transaction on `write_db` (scrud's resource
database, `core.writes.write_transaction`). An app's own models, routed to
another database (part B's), are not in that transaction: a rollback on a
400 does not undo their writes. Part B's ruling: an own-model router built
from scoped-rbac's blocks does not use `entry` (the README's example has no
`entry` decorator), and `ModelWorkflow.save_checked` opens its transaction on
the model's write database (`router.db_for_write(model)`), so its write and its
workflow check roll back together there. `entry` stays on scrud's write
database for routes that use it. Test: a probe route under `entry` writing a
model of a second database and answering 400; the row should be rolled back.

<a id="ninja-computed-link-none"></a>
## ninja-computed-link-none: `computed_link` accepts "no type"

`core.computed.computed_link(request, None)` returns `None` for a missing
resource type. Accepting "no type" is a smell in a typed core function: the
caller should decide. Left as is for now because DRF's computed view passes
`None` on purpose: `ComputedResourceViewSet.retrieve` calls
`computed_link(request, resource_type)` with `None` for a viewset that has no
`resource_type_name`, and relies on the `None` it gets back. Tightening
needs that caller to skip the call first; ninja's routes never pass `None`
(the callers check first). Test: once the DRF view skips the call, assert
that `computed_link(request, None)` raises `TypeError`, and that a
`ComputedResourceViewSet` subclass without `resource_type_name` still
answers 200 without a `Link`.

<a id="ninja-negotiation-compact-problem"></a>
## ninja-negotiation-compact-problem: ninja decides a problem's compactness by its Link header

Ninja's negotiation renders a problem compactly when the response carries the
problem-details `Link`, a stand-in for "went through scoped-rbac's handler".
A `SCRUDFUL["ERROR"]` entity whose Links come first would diverge: DRF
renders it compact, ninja indented. Not reachable with the shipped error
entity. Fix: have the handler mark the response (an attribute) and read that.
Test: set `SCRUDFUL["ERROR"]` to an entity with its own Links first, request
a 404 with `Accept: application/json; indent=4`, and compare both front ends.

<a id="scoped-rbac-ninja-http404-message"></a>
## scoped-rbac-ninja-http404-message: the ninja handlers drop an `Http404`'s message

`install_error_handlers` answers any `Http404` with "Not found.", where DRF
keeps the exception's message. scrud re-raises its collection routes' and
its computed routes' (a `compute`'s) as `HttpError(404, message)`, and a
`compute`'s `PermissionDenied` as `access.AccessDenied(message)` (the
handler answers a Django `PermissionDenied` with the default message).
Test (upstream): a handler raising
`Http404("No such schema.")`; assert the problem's `detail`.

<a id="ninja-computed-read-before-compute"></a>
## ninja-computed-read-before-compute: ninja's computed GET reads the type before `compute` and on a 304

`ninja/computed.py` loads the resource type (`_resource_type`) before it
calls `compute`. The DRF view (`scrud_django/computed.py`) computes first,
answers a 304 without loading the type, and loads it only for the `Link`.
With the type's row missing, ninja answers the lookup's `Http404` as
"Not found." (scoped-rbac drops the message) where DRF answers whatever
`compute` raises first or the lookup's own message; every 304 on ninja costs
one extra query. Reachable only with a missing type row, and it changes
queries and that one message, not any other answer. Fix: pass the slug to
`computed_answer` and load the type only after the 304 check, as DRF does.
Test: a computed GET and a conditional GET, counting queries on both front
ends.

<a id="type-spec-copy-pickle"></a>
## type-spec-copy-pickle: specs the helpers build cannot be deep-copied, pickled or turned into dicts

`TypeSpec._storage` is a `MappingProxyType`, so for a spec from
`json_resource_type_spec`, `computed_resource_type_spec` or
`built_in_type_specs`, `copy.deepcopy`, `pickle.dumps` and
`dataclasses.asdict` raise `TypeError: cannot pickle 'mappingproxy' object`
(`copy.copy` works). It bites a spec kept in settings that a test
deep-copies, or a debugging dump. Fix: store the arguments as a tuple of
pairs (or a plain dict) and build the mapping in `_registration_arguments`,
or give `_BuiltTypeSpec` a `__reduce__`. Test: deep-copy and pickle each
helper's spec and compare it equal to the original.

<a id="type-spec-media-types-twice"></a>
## type-spec-media-types-twice: the document media-type set is declared twice

`registration.DOCUMENT_MEDIA_TYPES` and the `DocumentMediaType` `Literal`
can drift apart. Fix: `DOCUMENT_MEDIA_TYPES =
frozenset(typing.get_args(DocumentMediaType))`, and type
`_BuiltIn.document_media_type` as `DocumentMediaType | None` (it is
`str | None`). Test: assert the two are equal.

<a id="ninja-reserved-slugs"></a>
## ninja-reserved-slugs: `RESERVED_SLUGS` is public, copies scoped-rbac's prefixes and leaves out the docs routes

`scrud_django.ninja.api.RESERVED_SLUGS` is a public constant that lists
scoped-rbac's route prefixes by hand (a test pins drift in CI, but an app
running a newer scoped-rbac with a new route has no protection) and omits
`docs_url` and `openapi_url`: `api(types=[spec("docs")], docs_url="/docs")`
is accepted. Part C's slug registry (spec 3.1, R7) is likely to replace it.
Until then: make it private, or derive the first path segments from the
routers `api()` mounts (as the test does) plus `docs_url` and `openapi_url`
when given.

<a id="type-spec-nits"></a>
## type-spec-nits: small leftovers in the `TypeSpec` and `api()` code

- `TypeSpec._build` is a `classmethod` that ignores `cls`: `Subclass._build(...)`
  returns a `_BuiltTypeSpec`. Make it a `staticmethod` or a module function.
- `_check_specs(specs: Sequence[object])` gives mypy `attr-defined` errors on
  `api.py` (outside the core gate). Narrow with a `TypeGuard`, or annotate
  after the `isinstance` loop.
- Two `api()` calls in one process may register one IRI under two slugs
  (rows keep the first, routes use the second). Part C's process-wide
  registry (R7) is already planned; noted only.
- Confirmed for API versions (`api(label=...)`, which register a type's
  hooks, slug and catalog entry per version: `core.types.type_options`,
  `slug_for`, `route_name`): versioned routing no longer reads the
  `ResourceType.slug` column. A version's routes read their type by IRI
  (`registration.get_resource_type_for_iri`), and its links name the
  version's own routes (`route_name`), so one IRI is served as `todo-lists`
  in v1 and `todo-items` in v2 while its row keeps the first registration's
  slug (a versioned registration never rewrites it, under `DEBUG` too;
  `tests/test_versioned_registries.py`); a computed type's `compute` is
  found by the slug the serving version serves it under
  (`core.types.served_slug`). Unversioned routing still reads a type by
  its slug (`get_resource_type_for`), as before versions, and the UI's
  pages still start from the slug in their URL (Part B binds the UI to a
  version).

<a id="scoped-rbac-checks-before-405"></a>
## scoped-rbac-checks-before-405: proposal, catch `AuthenticationError` from `resolve_user` before a 405

Upstream, `scoped_rbac.ninja.blocks._checks_before_405` catches only
`access.AccessDenied` from `resolve_user`, so a `NINJA_USER` hook raising
ninja's `AuthenticationError` on a method a ScrudfulRouter path does not
route escapes as a 500. scrud works around it on every route `api()` mounts
(`entry.authenticate_first`, scoped-rbac's role routes included; 68022e6),
pinned by `tests/test_front_end_parity.py::test_failing_credentials_are_refused_alike`.
A ScrudfulRouter an app adds itself is not covered, and the upstream
proposal is still open (catch `AuthenticationError` too): a hook raising `AuthenticationError`, PATCH a `crud_router` path,
assert 401.

<a id="ui-page-body-size-limit"></a>
## ui-page-body-size-limit: a UI write over Django's upload limit gets Django's plain 400, not the API's 413

A UI page's write (`scrud_django.ui.pages`: a POST to a list, a PUT of an
item) reads its body with `scrud_django.core.bodies.request_json`, which reads
`request.body`, so Django's `DATA_UPLOAD_MAX_MEMORY_SIZE` (2.5 MB by default)
applies: a larger body raises `RequestDataTooBig`, which `error_answer` does
not map, so no page answers it and Django's own plain 400 page (its
`SuspiciousOperation` answer, `text/html` without the UI's notice or headers)
is the response. The API refuses the same body too, but as a 413 problem
("Content Too Large", `scoped_rbac.problems.REQUEST_TOO_LARGE_STATUS`).
Checked when recording: a PUT of a to-do list whose title is 3,000,000
characters answers 400 (Django's "Bad Request (400)" page) at its UI URL and
413 (`application/problem+json`) at its `/api/` URL. The test that would
expose it: that PUT, asserting the page's status equals the API's (413) and
that it answers a UI notice. A fix maps `RequestDataTooBig` to the 413 in
`core.errors.error_answer` (or in `request_json`). Not fixed here (Task 5a,
fix round 1: recorded only; the review's premise that the API accepts the
larger body did not hold).

<a id="ui-included-before-api"></a>
## ui-included-before-api: no check names a URLconf that includes the UI first

When a project includes `scrud_django.ui.urls` before its API under the same
prefix, the UI declines every type it would shadow (a re-entered decision
answers "not served"; `tests/test_ui_routes.py`), so the API's JSON stays
reachable, but those types have no UI pages and no system check says why:
W003 asks `refusal`, which resolves to the API's views, and W004 sees the
routes. The docs say to include the UI last. A check could call
`pages.served(slug)` for each asked slug whose `refusal` is `None` and name
those a re-entry declined. Also: W005's message says a slug's pages are among
the UI's own routes; for the CSS/JS file segments that holds under a
published prefix (the middleware takes that segment for the file route), not
at the unprefixed UI, where only `<segment>/<name>/<etag>.css` is taken.

<a id="no-drf-namespaced-ui-mount"></a>
## no-drf-namespaced-ui-mount: without DRF, the UI tests mount the ninja test types outside any namespace

Without DRF (`SCRUD_TEST_NO_DRF=1`, CI's `test-no-drf`), the UI and studio
suites (`tests.mounted_urls`, `mounted_no_studio_urls`, and the root
`tests.no_drf_urls`) mount the test types' ninja routes outside any URL
namespace (`tests.ninja_api.PATTERNS`), as `tests.urls` names the DRF routes,
so that their bare `reverse("todos-list")` keep working. A ninja-only project
includes its `api()` under its namespace (`scrud`, or the API's
`urls_namespace`), where a bare DRF-style name does not reverse: a bare
`reverse("<slug>-list")` creeping into UI code (instead of
`core.urls.api_reverse`) would pass the no-DRF run and fail such a project.
`tests/test_ui_on_ninja.py` runs some UI paths on the namespaced
`tests.ninja_ui_urls`, not all. The fix: mount the test types' ninja API under
its namespace in those URLconfs and move the UI tests' `reverse` of API routes
to `api_reverse`. The test that would expose it: the UI suites run on a
URLconf with the ninja API namespaced (`tests.ninja_ui_urls`) failing on a
bare `reverse` in UI code.

<a id="versioned-computed-row-churn"></a>
## versioned-computed-row-churn: registrations of one computed type with different documents rewrite its stored schema and context

A computed type registered several times with different schema or
context functions under one IRI (by several API versions, as
`tests.versioned`'s `word_count_v1` and `word_count_v2` are, or by two
unversioned registrations, which both build: computed registrations of
one IRI by different labels, or unversioned, are not compared; one
label's are, `versioned-redeclared-documents`) has one `ResourceType`
row, whose schema and JSON-LD context are one `Resource` each. Each
registration (`TypeSpec.register(label=...)`, `ResourceTypeRegistration`
with the spec's `schema_func` and `context_func`) writes its own
documents into those Resources (`register_json_file`, which updates
them through `ResourceRegistration.update_locked`): each worker start
rewrites them twice, the first registration's documents and then the
second's (the second one's schema and context win), a new ETag each
time, as does every re-registration. The `ResourceType` row itself is not
rewritten: its foreign keys to those Resources do not change. The JSON
Schema and JSON-LD document types keep reversion history
(`uses_reversion`; the computed type itself is always stored with
`uses_reversion=False`), so each rewrite also adds a revision to the
document Resources, on every deploy, as each worker restarts.
Since versions serve their computed types' documents from their own code
(`scrud_django.core.documents`, `type-documents/<slug>/`), a versioned API
links to none of those Resources. Fix: a versioned registration of a
computed type stores no documents (or only the first version's), or the
Resources keep the unversioned registration's; and two unversioned
computed registrations of one IRI with different documents could be
refused, as two stored ones with different representations are. Test:
register `word_count_v1` for `v1` and `word_count_v2` for `v2` twice;
the type's schema Resource keeps its ETag across the second round (it
changes today).

<a id="versioned-rbac-canonical-body"></a>
## versioned-rbac-canonical-body: grant conditions read each version's raw body

scoped-rbac evaluates a write's grant conditions and reads its target
contexts from the **raw request body** (`access.body_mapping(content)`,
`contexts_from(content)`), so they see the version's own shape. Today the
rule is that `rbac_context` and every body field a type's grants read keep
the same name, position and meaning in every version that serves the type
(spec section 3a, option b); `scrud_django.E018` checks only what it can,
that each version's input schema has `rbac_context` at one path with one
type. Fields read inside CEL conditions are grants' data and are not
checked.

Deferred (option a): a per-version mapping from the version's body to one
canonical form, against which conditions and contexts are evaluated. It
removes the rule but needs a scoped-rbac API change (a hook between the
body and its evaluation). Test that would expose the gap: serve one
own-model type in v1 and v2, v2 renaming a field a condition reads
(`title` to `headline`), with one grant conditioned on `title != ""`. The
same write through both versions would answer differently (v2's body has
no `title` for the condition to read); the test fails until a canonical
body is evaluated. `tests/test_versioned_rbac.py` shows the
passing case, a condition on `rbac_context`.

<a id="versioned-e014-blind-spots"></a>
## versioned-e014-blind-spots: E014 misses a version built outside the URLconf's import

`scrud_django.E014` reports a version "declared and not routed" only when
`scrud_django.ninja.versions.declared_in(label)` is the URLconf's module
name, which `note_built` records when the API is built while that URLconf
is still importing (`core.urls._urlconf_importing`). Two cases slip
through:

- A version first built elsewhere, say in an `AppConfig.ready()` or a
  module the URLconf imports after it was already imported by something
  else, has `declared_in` `None`: it is never reported as unrouted, though
  none of its routes is served and no link into it reverses.
- After `importlib.reload` of the URLconf (or any rebuild outside its
  first import), the URLconf module already has its `urlpatterns`, so
  `declared_in` becomes `None` and a version that the reloaded URLconf no
  longer routes is not reported either.

Fix: record what a URLconf declares from the URLconf itself (a module
attribute the check reads, or the versions reachable from its
`urlpatterns`' `ScrudNinjaAPI`s and their `based_on` chain) instead of
inferring it from import timing, or report every registered version not
routed as a Warning. Test: a URLconf module that imports a helper module
which builds `api(label="ready-built")` at its own import, the helper
imported first by an `AppConfig.ready()` stand-in (import it in the test
before the URLconf), the URLconf routing none of it: `check_api_versions`
reports nothing today, and should report `E014`; and the same with
`tests.version_unrouted_urls` reloaded (`importlib.reload`) before the
check: `unrouted` is reported before the reload and not after.

<a id="versioned-redeclared-documents"></a>
## versioned-redeclared-documents: a version declared again alike replaces its documents in place

A label's declaration is fixed for the process (its served set, its
`ApiVersion`, its governance, its types' hooks and its computed types'
specs are compared, and a different one is `ImproperlyConfigured`).
The documents of a type the version serves through a type spec are
covered. A later registration of a computed type's IRI under the same
label whose `schema_func`, `context_func` (by
`registration._same_argument`) or slug differs from the label's earlier
spec is refused before anything is registered
(`registration._refuse_other_computed`; when `api()` built the label
before, another slug is also another served set, which `check_served`
refuses first). A router factory registering documents
(`ApiContext.register_documents`) for a type the version serves through
a type spec (stored, computed or built-in) is refused, and so is a type
spec of a type whose documents a factory of the version registered,
whichever comes first (`registration.claim_router_documents`). A
factory registering documents through a context of another label than
the API `api()` is building (`ninja.versions.building_router`) is
refused. A build refused any of these ways leaves that type's documents
in place (`tests/test_versioned_registries.py`,
`::test_a_label_declared_again_with_a_computed_types_other_documents_is_refused`,
`::test_a_router_factory_cannot_register_a_type_specs_documents`,
`::test_a_type_spec_cannot_take_a_router_factorys_documents`,
`::test_a_router_factory_registers_documents_only_for_its_own_version`).
Still open: the documents an own-model router factory registers for its
own model's type (`ApiContext.register_documents`,
`core.documents.register_documents`) are not compared: a second URLconf
declaring the same label alike, whose factory under the same prefix
registers another schema or context callable for the same IRI, replaces
the first build's in place, and the first URLconf's `type-documents/`
routes and `Link`s then serve the second's documents. Fix: refuse, in
`register_documents`, a version registering a type's documents again with
other ones (compared as the hooks are, by value), or compare them in the
served set. Test: build `api(label="docs-twice", routers={"posts/": f})`
twice, the second factory registering another `schema` mapping for the
same IRI; today `documents_for("docs-twice", iri).schema` is the second's,
and the second build should be `ImproperlyConfigured`, the first's kept.

<a id="versioned-e015-own-model-iris"></a>
## versioned-e015-own-model-iris: E015 cannot see the IRIs own-model routers serve

`scrud_django.E015`'s IRI branch (`ninja.versions.slug_conflicts`: a type
IRI served under two slugs within one version) reads the version's type
specs only, and `api()` already refuses two of its own specs sharing an
IRI (`_check_specs`), so in practice E015 only ever reports a slug
collision involving a router's prefix. An own-model router factory
declares no IRI (it is `callable(ctx) -> Router`). What is caught
elsewhere: two factories that register documents for one IRI at two
prefixes, or a factory registering documents for a computed type's IRI
under another slug, raise `ImproperlyConfigured` while the version is
built (`core.documents.register_documents` keeps one slug per IRI per
version). What is not caught:

- a **stored** type (`json_resource_type_spec`, which registers no
  version documents) served at one slug and an own-model router serving
  the same IRI at another prefix, whether or not its factory calls
  `ctx.register_documents`;
- factories that **register no documents** (`ctx.register_documents` is
  optional) serving one IRI at two prefixes, or one IRI a type spec also
  serves.

Either way two slugs answer the one IRI in one version. Fix: have
`slug_conflicts` also read the documents the version registered
(`core.documents`, which knows the slug of each IRI a factory registered,
covering the first case when the factory registers them), and let
`ApiContext` record the IRI a factory serves even when it registers no
documents (a `ctx.serves(iri)`, or the governed models' IRIs from
`core.transitions._SERVED_BY` with the prefix `api()` was building,
`ninja.versions._building`). Test: a URLconf with one version serving
`tests.versioned.folders_spec` (`tests://Folder` at `folders`) and, at
`binders/`, a factory calling `tests.versioned._read_router(ctx,
model=Note, iri=FOLDER, schema=NoteOut, name="binder")`: it builds
without error, and `check_version_slugs` reports nothing today; it
should report `E015` naming `tests://Folder` and both slugs. The same
with a factory that returns a plain `ScrudfulRouter` for `FOLDER` without
calling `ctx.register_documents`.

<a id="model-workflow-write-if-match"></a>
## model-workflow-write-if-match: `ModelWorkflow.write` and `.delete` take no expected ETag

A hand-written route writing through `ModelWorkflow.write` or `.delete`
gets every RBAC and workflow check a scrud own-model route applies, but
no conditional request: `write` and `delete` evaluate no `If-Match` (412)
and require none (428), as scrudful's routes do before calling
`save_checked`. Two clients that read one row and then write it through
such a route both succeed, the second silently overwriting the first,
unless the route compares an ETag itself; and a route that compares it
before the call does so outside the lock, so a write can land between
its comparison and `write`'s lock. Fix: an optional keyword
(`expected_etag=`, with the route's `etag_func`, or a callable deciding
from the stored row) checked in `_save_checked` and `_delete_checked` on
the row `_lock_current` read under `select_for_update`, before the
object check, raising a precondition failure the route answers as 412
(`scrud_django.core.errors.precondition_answer`'s shape), with nothing
saved or sent. Test (in `tests/test_model_workflow_write.py`): read a
`Post`, take its ETag (`tests.versioned._etag_of(PostOutV1)`), update it
through `POST_WORKFLOW().write(...)` once, then call `write` (and, on a
second row, `delete`) again with the first ETag as the expected one: it
should be refused as a failed precondition, the row as the first write
left it and no `scrud_post_save` sent; today there is no keyword, and
the second write overwrites the first.

<a id="scoped-rbac-create-recheck-skips-contexts-for"></a>
## scoped-rbac-create-recheck-skips-contexts-for: a create's post-save check skips a model whose contexts come from a relation

Upstream (scoped-rbac, not edited here). `access.SaveCheck.create`, which
`scoped_rbac.ninja.save_checked` runs, rechecks a created object only when
it has an `rbac_context` or `rbac_contexts` of its own
(`access.has_contexts`), even when `contexts_for` is passed. So for a model
whose contexts come from a relation (`tests.checklists.ITEM_WORKFLOW`: a
`ChecklistItem` is in its checklist's context), a create is authorized only
in the contexts the request names (the body's `rbac_context`, default
`""`), never in `contexts_for(obj)`, where the row lands: a user who may
create items in `""` creates one under a checklist in "b", where they may
not even read it. An update is rechecked in `contexts_for(obj)` whether or
not the object has contexts, so only creates are affected. scrud works
around it in `ModelWorkflow._save_checked` (`_recheck_created`): for a
created object without contexts of its own it runs
`access.recheck_saved` in `contexts_for(obj)`, in the write's transaction,
so `ModelWorkflow.write` and `save_checked` both refuse it
(`AccessDenied`, rolled back). The upstream fix to propose: when
`contexts_for` is given, `SaveCheck.create` rechecks every created object
in it, skipping only an object without contexts and without a
`contexts_for` (the `User` case, #15). Test (upstream): `save_checked(...,
instance=None, contexts_for=lambda o: [o.parent.rbac_context])` by a user
who may POST in `""` only, creating a child of a parent in "b": it should
raise `AccessDenied` and leave no row; it returns the child today. Then
drop `_recheck_created`
(`tests/test_model_workflow_write.py::test_a_create_is_authorized_in_the_contexts_the_row_lands_in`
keeps the behaviour pinned).

<a id="scrud-500-detail-message"></a>
## scrud-500-detail-message: a 500 `ScrudException` answers its internal message as `detail`

A `ScrudException`'s `detail` is the message it was raised with
(`ScrudException.__init__`), and `response_data` answers it as the problem's
`detail` (`scrud_django/exceptions.py`), whatever the status. For a client's
error (a 400 `WorkflowTransitionError`) that message is meant for the
client. For a server error it is not. `CheckedBodyMismatch` (500), whose
message names the model's app label, the primary key, the type IRI and the
fields that differ, is done: it is built with its generic `default_detail`
as its `detail` (so `str()`, `as_drf` and DRF's own handler answer no
internals), keeps the message on `diagnosis`, which is logged once at
ERROR on `scrud_django.errors` where it is raised, and its `response_data`
answers the generic detail on both front ends and in the UI's notices
(`tests/test_ninja_own_models.py::test_an_own_model_route_answers_a_mismatched_save_without_its_internals`,
`tests/test_core_errors.py::test_a_checked_body_mismatch_answers_its_generic_detail_and_logs_the_message`,
`tests/test_core_errors.py::test_a_checked_body_mismatch_carries_its_diagnosis_apart`).
What remains is the general case: any other `ScrudException` raised with a
status of 500 or more (a subclass of an adopter's, or a plain
`ScrudException(message)`, whose class default is 500) still answers its
message as `detail` through scrud's error handlers (ninja's
`errors.install`, DRF's `scrud_exception_handler`, the UI's
`error_answer`). Fix: in `ScrudException.response_data`, for a status of
500 or more, answer `default_detail` as `detail` and log the message at
ERROR (as `CheckedBodyMismatch`'s raise site logs its `diagnosis`). Test: a route
raising `ScrudException("internal tests.Article")` answers 500 whose body's
`detail` is `ScrudException.default_detail` and does not contain
`tests.Article`, on ninja and DRF alike; it contains it today.

<a id="unversioned-slug-column-ambiguity"></a>
## unversioned-slug-column-ambiguity: outside any API version, a slug is read by the slug column, which can name another type's row

`registration.get_resource_type_for(slug)` outside any API version (an
unversioned ninja API, the DRF routes) reads
`ResourceType.objects.filter(slug=slug)`, the latest revision, oldest row
first. The slug column is not unique: a row keeps the slug of its type's
first registration, and an API version may serve its type under a slug
an unversioned API later uses for another type. The unversioned type's
routes then read the version's type's row (the older row of the slug),
validating and storing their writes against the other type's schema.
This predates API versions (two types stored with one slug), but versions
make it reachable by configuration alone. Inside a version, such a slug
is read by its type's IRI (`scrud_django.core.types.unversioned_type_iri`,
`tests/test_versioned_registries.py::test_inside_a_version_an_unversioned_slug_resolves_by_iri`);
outside any version it is not. Fix: outside a version, read a slug an
unversioned registration names (`core.types._SLUG_IRIS`) by its IRI,
keeping the slug column for a slug no registration in this process names
(rows registered by another process, built-in types), and consider an
`E0xx` check for two registered types whose rows share a slug. Test:
register `json_resource_type_spec("tests://A", "things")` for a version
(its row first), then `json_resource_type_spec("tests://B", "things")`
unversioned; outside any version, `get_resource_type_for("things")` should
answer B's row (it answers A's).

One type registered under two slugs reaches it without a database error.
Outside `DEBUG` a stored row keeps its slug (`ResourceTypeRegistration`;
under `DEBUG` an unversioned registration writes its own, a version's
never does), so once a version has stored the type's row first under its
slug (`spec.with_slug("b").register(label="pvx")`), an unversioned
registration of the same spec under `"a"` (`spec.register()`) leaves the
row at `b`: outside any version `get_resource_type_for("a")` is `Http404`,
so every request to the unversioned API's routes for the type answers
404, and its unversioned catalog entry is added under the row's slug
(`services.add_service(type_uri, self.resource_type.slug)`): `b`, not
`a`, so the unversioned API's catalog lists the type under a slug it does
not route, or, should it serve another type as `b`, links there. Which
registration runs first decides it: URL pattern order, or a row an
earlier deploy stored. Fix (beside the one above): add the unversioned
catalog entry under the registering slug, not the row's, and read an
unversioned slug `_SLUG_IRIS` names by its IRI. Test (in
`tests/test_versioned_registries.py`, `DEBUG` off): register a stored spec
with `with_slug("b").register(label=...)`, then the spec under `"a"`
unversioned; outside any version `get_resource_type_for("a")` should
answer the type's row (it raises `Http404` today), and the unversioned
catalog should hold the type under `a` (it holds `b`).

A deferred registration reaches the same ambiguity. An unversioned
registration of a type under slug `a` whose row write fails on a database
error is left pending by `a` (`register_or_defer`); a version then
registering the same type under another slug
(`spec.with_slug("b").register(label=...)`) writes the row as `b`. Its
commit forgets what is pending by `b` or by the IRI (`_written`), not
the entry pending by `a`, so it stays: every read of `a`
(`retry_registration`) registers the type again, which keeps the stored
slug `b` (outside `DEBUG`), and raises `ImproperlyConfigured` ("... is
stored with the slug 'b', but its routes were built for 'a' ..."),
rolled back, pending again.
With the database down at startup, both registrations are left pending,
and which slug the row takes depends on which route is hit first: a read
of `a` first writes `a` and forgets the version's entry (a version reads
its type by IRI, whatever the slug); a read of the version's route first
writes `b`, and `a` then raises on every read. The pending-by-slug retry
and its slug check predate the versioning work. Test (in
`tests/test_versioned_registries.py`): register a type unversioned under
`"a"` with the type database failing (as `tests/test_type_registration.py`'s
`deferred_routes` does), then `spec.with_slug("b").register(label=...)`
with it back; `retry_registration("a")` raises `ImproperlyConfigured`
today, and should serve the type (or the version's registration should be
refused, or forget the entry pending by `a`).

<a id="e018-allof-union"></a>
## e018-allof-union: E018 unions the types of a path reached through allOf

E018's path merge (`scrud_django/checks.py`) unions the types of a path
reached more than once, including through `allOf`, where the real constraint
is the intersection: `allOf` parts giving `rbac_context` string and integer
read as `['integer', 'string']` although nothing satisfies both, a false
negative (an over-approximation). Test: in `tests/test_versioned_rbac.py`, a schema
whose `allOf` parts give `rbac_context` `string` and `integer`; the check
should treat the path as unsatisfiable, and reads it as either type today.

<a id="versioned-failed-build-reset"></a>
## versioned-failed-build-reset: a failed first build forgets registrations made outside the factory

When a label's first build fails, `api()` (`scrud_django/ninja/api.py`) calls
`_forget_version(label)`, holding `building_version(label)`, which also
forgets registrations made under that label outside the factory before
`api()` (`govern(label=...)`, `register_type_options(label=...)` from another
module). Django retries a failed URLconf import on the next request, so after
a transient failure those registrations are silently gone. (The branch
restoring a directly registered `ApiVersion` is tested:
`tests/test_versioned_registries.py::test_a_failed_first_build_registers_the_earlier_version_again`.)
Test: in `tests/test_versioned_registries.py`, `govern(..., label="v1")` at
import, then an `api(label="v1", ...)` whose factory raises once, then a
successful retry; the governance should still be registered, and is not
today.

<a id="e017-by-value"></a>
## e017-by-value: E017 compares governance by identity, a rebuild by value

E017 (cross-version governance) compares `Governed.same_state` with `==`
(identity for functions), while a same-label rebuild compares by value
(`_same_registration`, `core.types._same_hook_code`): two versions whose
factories each build an inline `contexts_for` lambda get E017. It fails
closed, and the README asks for callables defined once. Test: in
`tests/test_versioned_workflow.py`, two versions whose factories build the same inline
lambda for one model; E017 should not be raised, and is today.

<a id="version-namespace-held-by-unversioned"></a>
## version-namespace-held-by-unversioned: an unversioned API can take a version's namespace

`register_version` refuses only the exact default namespace `scrud`; an
unversioned `api(urls_namespace="scrud-v1")` (any namespace a version holds)
is still taken for that version by `version_for_namespace`
(`scrud_django/ui/conf.py`, `core/urls.py`, `ui/embed.py`). E010 catches it
only when both are routed in one URLconf. Test: register version `v1`, then
build an unversioned `api(urls_namespace="scrud-v1")`; it should be
`ImproperlyConfigured`, and builds today.

<a id="public-stored-check-helper"></a>
## public-stored-check-helper: the own-model router's stored_check is copied three times

The own-model router's `stored_check` is copied in the README,
`tests/own_models.py` and `demo/articles/api.py`, and mirrors the private
`ModelWorkflow._stored_check`; a public `ModelWorkflow.stored_check(request)`
would cut the drift. A router that omits `check_stored=` is the remaining
load-to-lock race (see `own-model-load-to-lock-race`). Test: a router built
with `ModelWorkflow.stored_check(request)` passed as `check_stored=` should
refuse a row moved between load and lock, in `tests/test_ninja_own_models.py`.

<a id="e018-cross-reference-walk"></a>
## e018-cross-reference-walk: E018's schema walk grows factorially with cross-referencing models

`scrud_django.E018` reads each version's input schema with
`checks._rbac_contexts`, which follows each local `$ref` (through
`_subschemas`) once per property path, not once per schema: a `$ref`
already followed on the current path is skipped, but the same `$defs`
entry is walked again under every other path that reaches it. For models
that each reference all the others (`M0.to1 -> M1`, `M1.to0 -> M0`,
`M1.to2 -> M2`, ...) the number of paths is roughly factorial in the
number of models. Measured on a root `$ref` to `M0` with `n` models,
each with an `rbac_context` and a `$ref` property to every other: n=5 65
paths, n=6 326, n=7 1,957, n=8 13,700 (about 96,000 walk calls,
0.06-0.12 s), about seven times more per added model, so a dozen such
models would make `manage.py check` (and so `runserver` and `migrate`)
take minutes. A plain DAG does the same, with no cycle: one submodel
used through two fields per level doubles the paths per level (width 2,
depth 18: 1.2 s), so models that merely share a submodel are not
unaffected; trees and one self-reference are. Not fixed: the result is
correct, only slow.

Fix: memoise the `rbac_context` placements found under a `$defs` entry,
keyed by the ref (and the refs that make it a cycle on the current path),
and prefix them with the path that reaches it; or report a path that
passes through a `$defs` entry already walked once, under its first
path, so that each definition is read once. Either must keep reporting an
`rbac_context` reached only through a cross-reference (E018 compares the
paths). Test: build `n` fully cross-referencing models (as above, n=10),
assert `check_rbac_context_versions` answers within a bound (say 1 s),
and that a version moving one model's `rbac_context` is still an E018.

<a id="checked-create-mti-parent-race"></a>
## checked-create-mti-parent-race: a multi-table create whose save writes onto a stored ancestor row is not refused

A checked create (`ModelWorkflow.write` or `.save_checked`, `instance`
`None`) refuses `values` naming any key the database assigns (an
`AutoField`-family primary key, or a multi-table root ancestor's) before
any lookup, and `values` naming the natural key of a stored row of the
child or of any ancestor (`_refuse_stored_key`, a lookup that takes no
lock). After the save it requires the returned object to
be a row the save inserted (a `post_save` of the workflow's concrete
model with `created`). That check sees the workflow model's own row
only. Django sends `post_save` for the child's class only, never for its
parents: when a child is saved onto a stored ancestor row, Django updates
that row (no signal) and inserts the child, with `created` true, so the
after-save check does not see the parent's update. This holds for any
multi-table chain, whoever chooses its keys, in two ways:

* a racing natural key: a concurrent write stores an ancestor row with
  the natural key `values` names after the lookup; saving the child
  copies the key onto the parent link and updates that row. Narrow: a
  concurrent creator must pick the same natural key in that window;
* a route's `save` that sets the parent link itself (`values` naming no
  key, and a `save` that builds `obj = Story(entry_ptr_id=victim.pk,
  **values)`, calls `obj.save()` and returns `obj`, as the pinned test
  does; a `save` returning `None` is refused first, by scoped-rbac's
  `TypeError`, and rolled back):
  the stored `Entry` row is overwritten with `values` and moved into
  their context, whatever its key's kind (an `AutoField` included, as
  the refusal reads `values`, not what `save` builds). The README tells
  a route never to do this; nothing enforces it;
* the same on an update (`instance` given): a route's `save` that sets a
  parent's key or a parent link itself (`values={"title": ...}`, then
  `obj.id = victim.pk; obj.save()` on a `Clip`, whose primary key is its
  own `code`) saves the parent's row at that key, overwriting another
  `Entry` and moving it into the clip's context. The update's key check
  (`_refuse_changed_keys`) reads `values` only, and scoped-rbac's
  `PrimaryKeyChanged` compares the model's own primary key only, which
  did not change. On a model with no parents, a `save` changing `pk` is
  refused by `PrimaryKeyChanged` unless the save restores it: a `save`
  that sets the model's own primary key to another stored row's, saves
  (overwriting that row), then sets it back before returning is
  accepted. The README tells a route's `save`, a create's or an
  update's, never to set a key itself (its own primary key, a parent's
  key or a parent link); nothing enforces it. A cheap partial fix for
  the own-model case: `_recording_saves` is open during an update too,
  so a recorded `post_save` of the workflow's concrete model at any
  other primary key than the stored row's could be refused as the
  logged `CheckedBodyMismatch` (test: a `Post` update whose `save` sets
  `pk` to a victim's, saves, restores it and saves again: refused, the
  victim unchanged). An ancestor row sends no `post_save`, so the parent
  case stays open.

Not closed. Reading the ancestor row back after the save cannot detect
it (the UPDATE writes every column, so the row holds what the save wrote
either way), nor can a `pre_save` snapshot (the parent is saved without
a signal); no portable detection exists. Fix: tell the parent's insert
from an update, as a database-specific check does (on PostgreSQL, the
ancestor row's `xmin` against the transaction's id), or record the
ancestors' saves through `Model._save_parents` / `_save_table` (Django
internals), or serialize checked creates of one natural key (an advisory
lock on the model and key, which covers checked writers only, not a
route's own parent link), or refuse a multi-table child create naming a
natural key whose ancestor row is not stored at all. The stored-key
lookup (`_refuse_stored_key`) no longer locks; under MySQL or MariaDB at
REPEATABLE READ (Django's MySQL backend defaults to READ COMMITTED; an
app opts in through `OPTIONS["isolation_level"]`), a locking read
(`select_for_update()`) of a missing unique key takes a gap lock, which
blocks another transaction's insert of that key until the checked
create commits, on the ancestor tables it looks up too: a possible
partial fix on that configuration only (two such checked creates of one
key would deadlock, and one be rolled back). A reviewer's
suggestion for creates: on Django 5.0 or later, `save(force_insert=(Model,
*parents))` forces an INSERT on every table of the chain, so an
existing ancestor row fails the insert (its unique key) instead of being
updated. A create save the library owns (`save=None` meaning
`model(**values).save(force_insert=...)`, or an exposed helper building
it) would close the race for the routes that use it, and the checks
before the save would then only give the friendlier 400s; a route's own
`save` stays as open as today. Tests (in
`tests/test_model_workflow_write.py`, `pytest.mark.xfail(strict=True)`
pinning today's acceptance; make them plain tests with the fix):
`test_a_parent_row_stored_between_the_lookup_and_the_save_is_refused`
(a `save` that inserts the catalog row with the named key without a
signal, `Catalog.objects.bulk_create`, standing for the concurrent write,
then saves the volume with that key) and
`test_a_child_create_whose_save_sets_the_parent_link_is_refused` (the
`Story` save above, onto an `Entry` in another context): each must be
refused, rolled back, the ancestor row unchanged, and send no
`scrud_post_save`. For the update, a test of a `Clip` in "a" whose
route `save` sets `id` to an `Entry` in "b" (`values` naming only the
title): refused, rolled back, the entry unchanged.

<a id="checked-create-db-filled-keys"></a>
## checked-create-db-filled-keys: keys the checked create's refusal does not cover

The checked create refuses a named key the database assigns only when
the primary key (or the multi-table root's) is an `AutoField`,
`BigAutoField` or `SmallAutoField` (`ModelWorkflow._named_keys`). A
primary key the database fills by other means (a `db_default`, a
`GeneratedField`, an identity- or sequence-backed `IntegerField`, a
custom field with `db_returning`) is treated as a natural key: a stored
value is looked up and refused, but a free one is inserted as given, and
on PostgreSQL an explicit value does not advance the sequence, so a later
create is given that id and fails (a poisoned sequence). Fix: treat a
primary key as database-assigned when it has a `db_default`, is
generated, or has `db_returning` (and offer a hook for a field the model
knows is sequence-backed). Test: a model whose primary key is an
`IntegerField(primary_key=True, db_default=...)` (or a `GeneratedField`
where the backend allows it): a create naming a free key is refused with
`_ASSIGNED_KEY_MESSAGE`, nothing inserted. Such a key given `None` is
also refused today (`_INVALID_KEY_MESSAGE`, as a natural key's `None`
is), where the database would fill it; with the fix it names no key, as
an `AutoField`'s `None` does.

A composite primary key (Django 5.2's `CompositePrimaryKey`) named as
`pk` (a tuple) is among `_key_names` and is looked up, but its member
fields are not: a create whose `values` name a stored composite key by
its fields (`a` and `b` of `CompositePrimaryKey("a", "b")`) passes the
pre-save check, and the save's update is caught only after it
(`CheckedBodyMismatch`, a 500, rolled back), not refused as the client's
400. Neither form is tested. Fix: when every member field is named, look
their tuple up as the key (refused under the names given). Test: a model
with a `CompositePrimaryKey` and a create naming a stored row's key as
`pk` and by its fields: the 400 under each, nothing written (Django 5.2
or later only).

On update, a composite `pk` echoed back as a JSON list (JSON has no
tuple) compares unequal to the stored tuple, so an update echoing the
row's own key likely gets a false 400 ("A key cannot be changed."); and
a member field changed on update is caught only after the save, by
scoped-rbac's `PrimaryKeyChanged`, not before it. Test: an update of a
composite-key row echoing its `pk` as a list (expected: accepted), and
one changing a member field (expected: the 400 before the save).

<a id="checked-write-key-validators"></a>
## checked-write-key-validators: a key value beyond its field's length or precision is a 500 at the INSERT

A checked write (`ModelWorkflow.write` or `.save_checked`) refuses a key
value its field cannot take with the client's 400 ("Not a valid primary
key."): one `to_python` refuses or overflows on and an integer outside
the write database's column range (`_key_value`, `_in_column_range`),
and, on a create, `None` for a key the save does not fill
(`_named_keys`; a key with a `default`, a `uuid4` say, is filled, so its
`None` is accepted as naming no key). Nothing else of the field's
validation is run on the key. A natural key longer than its `CharField`'s
`max_length`, or a `DecimalField` key beyond its `max_digits` or
`decimal_places`, is looked up (no row has it), passes every check and
fails at the INSERT on PostgreSQL and on MySQL or MariaDB in strict mode
(`DataError`, a 500), while SQLite stores it as given. Any non-key field
of a checked write has the same gap; a route's input schema usually
bounds it, and a key is the one the checks claim to cover. Fix: in
`_key_value`, run the target field's validators on the prepared key
(`target.run_validators(key)`: `MaxLengthValidator`, the decimal
validator, Django's connection-based integer range validators) and answer
a `ValidationError` with the same 400. Test: a model with a
`CharField(max_length=N, primary_key=True)`, and a checked create naming
a key of N+1 characters: the 400 keyed by the name used, nothing
written, on every backend (SQLite included, where it is stored today).

Two more key values the checks are expected not to answer as the
database does (neither reproduced: the PostgreSQL and MySQL suites were
not run for them). A natural string key holding a NUL character
(`"a\x00b"`) passes `_key_value` (a `CharField` takes it), and on
PostgreSQL a create's lookup of it (`_refuse_stored_key`) is expected to
fail in the driver, which refuses NUL in a string literal (a 500 at the
lookup, before the save); refuse such a key with the 400 (on every
backend, or where the backend cannot store it). And the update's key
comparison (`_refuse_changed_keys`) is Python's, so on MySQL or MariaDB,
whose default collations ignore case, an update echoing a natural key in
another case (`"ABC"` for a stored `"abc"`) is expected to get the 400
("A key cannot be changed.") although the database counts the two equal
(a save of it would update that same row). Tests: a
`Tag` create naming `"a\x00b"` on PostgreSQL (the 400, nothing
written), and a `Tag` update echoing its slug upper-cased on MySQL
(decide whether that is accepted or kept as the 400, and pin it).

<a id="versioned-options-direct-register"></a>
## versioned-options-direct-register: a version's hooks registered directly are not compared with another version's

`core.types.register_type_options(iri, opts, slug=..., label="b")`,
called directly (not through a `TypeSpec`, which claims the type's
representation first: `registration.TypeSpec.register`), compares the
hooks of a stored type with its unversioned registration and with the
label's own earlier one (`_register_versioned`), but not with another
label's: after label `"a"` registered other hooks for the same stored IRI,
label `"b"`'s are recorded without complaint, and a write through `"b"`
skips `"a"`'s checks. `scrud_django.E016` reports it once both versions
are routed. Fix: in `_register_versioned`, compare a stored type's hooks
against the other labels' `_VERSIONED_OPTIONS` for the same IRI (as
against the unversioned registration), refusing any that differ. Test (in
`tests/test_versioned_registries.py`, with `_empty_registries`):
`register_type_options("tests://Direct", TypeOptions(checks=(_deny,)),
slug="direct", label="a")`, then `register_type_options("tests://Direct",
TypeOptions(), slug="direct", label="b")`: no error today; it should raise
`ImproperlyConfigured` naming the IRI and both labels, and leave `("b",
"tests://Direct")` out of `_VERSIONED_OPTIONS`.

Nor does a direct call compare kinds: `register_type_options` refuses a
computed registration of a stored type's IRI (or the reverse) through a
type spec only (`registration.TypeSpec.register` claims the IRI with its
kind; `versioned-kind-mismatch-with-unversioned`, done), while
`_register_versioned` compares an unversioned registration with a
version's only when both are stored. Test (same module and fixture):
`register_type_options("tests://Mixed", TypeOptions(compute=fn),
slug="mixed")` unversioned, then `register_type_options("tests://Mixed",
TypeOptions(), slug="mixed", label="k1")`: no error today; it should raise
`ImproperlyConfigured` naming the IRI, `'k1'` and both kinds, and leave
the versioned registries empty; the same in the reverse order (the
version's stored registration first, then the unversioned computed
one). Fix: compare kinds in `register_type_options` too, in both
branches, or make the direct call private to the claims.

<a id="checked-create-contradicting-key-names"></a>
## checked-create-contradicting-key-names: a create naming one key under two names with different values is a 500

A checked create (`ModelWorkflow.write` or `.save_checked`) whose
`values` name one key under two names with different values, `{"pk":
None, "id": <uuid>}` on a model whose UUID primary key has a `default`
(`tests.models.Ticket`), passes every check before the save:
`_named_keys` puts `pk` in `assigned` (a `None` key the save fills names
no key) and names `id`, which no row has. Django applies `pk=None` after
the fields, so the save fills a new uuid, and `_check_saved_body`
compares `id` with the saved row's: `CheckedBodyMismatch` (a logged 500,
rolled back, nothing written), the route's error for what is the
client's. Fix: refuse a body naming one key under two names with
different values (`RequestFieldsInvalidError`, 400, keyed by the names
used) before any lookup. Test (in `tests/test_model_workflow_write.py`):
a `Ticket` create with `{"pk": None, "id": str(uuid4())}`: the 400,
nothing written, nothing sent.

<a id="checked-write-keys-in-core"></a>
## checked-write-keys-in-core: the checked write's key checks live in the ninja adapter

The key checks of `ModelWorkflow.write` and `.save_checked`
(`scrud_django/ninja/workflow.py`: `_key_chain`, `_key_names`,
`_named_keys`, `_pk_parent_keys`, `_refuse_changed_keys`,
`_refuse_stored_key`, `_check_inserted`, `_record_save`, `_prepared`,
`_key_value`, `_in_column_range`; module functions and `ModelWorkflow`
methods) use only Django and `scrud_django.exceptions`, yet live in the
ninja adapter, where `CLAUDE.md` puts no domain logic (domain logic is
`core`'s). Fix: move them to a `core` module, tested on their own (not
only through `ModelWorkflow.write`), as a core function `ModelWorkflow`
calls (`core.transitions.checked_save`, which only marks a save as
checked, could call it too should it ever check keys). Deferred to keep
the API-versioning merge request's diff reviewable. Test: the moved
functions' own tests in `tests/test_core_*`, and
`tests/test_model_workflow_write.py` passing unchanged.

<a id="failed-build-leftovers"></a>
## failed-build-leftovers: a failed registration withdraws its claim but leaves its hooks and catalog entry

A registration that fails (`TypeSpec.register` raising) withdraws its
claim on its type IRI (`registration._claiming`), and so does an
unversioned `api()` build that fails after registering its types (a
router factory raising; `registration._withdraw_claims`), so that a
corrected one may register another schema or context. A row write it
left pending on a database error (`registration.register_or_defer`) is
dropped with its claim (`registration._forget_pending`), or with its
label when a version's failed first build is forgotten
(`registration._forget_representations`): run on the type's next read,
it would write the failed schema over a corrected registration's row. A
standing registration of the type pending under the same slug or IRI
stays pending (`registration._DEFERRALS`). The rest of what it recorded
stays: its hooks (`core.types._OPTIONS`, or
`_VERSIONED_OPTIONS` for a `TypeSpec.register(label=...)`, recorded by
`registration._register_type` before the row), its service-catalog
entry (`services.services`, or the version's), and, for a failed
`api()` build, the `ResourceType` row it wrote (a failed
`TypeSpec.register` rolls a written row back with its transaction; a
version's failed first `api()` build forgets the label's hooks, catalog
entries, documents, claims and pending row writes, through
`scrud_django.ninja.api._forget_version`, but not the row it wrote). So:

* a corrected `api(label=...)`, or an unversioned registration under
  another slug, with other hooks is refused, as "other hooks than its
  unversioned registration" (or "the slugs ... both register"), though
  no API serves the failed build's types;
* a corrected `TypeSpec.register(label=...)` with other hooks is refused
  as "again with other hooks than it registered before";
* the catalog lists a type no route serves until a registration
  replaces the entry;
* when an earlier unversioned build's claim stands, the failed build
  (same documents, other hooks, same slug) has replaced that build's
  hooks in `_OPTIONS`, with the replacement WARNING, as 0.18.0 did, and
  `_REPRESENTATIONS[iri].spec` keeps the failed build's spec: the
  standing build's routes run the failed build's hooks, and a version
  must bring those;
* a read of the type in another thread that starts the failed
  registration's pending row write before its claim is withdrawn (a
  request served while a URLconf's build is failing) still writes that
  row (`registration._retry_pending` runs it outside the process lock).

Test (a sketch, in `tests/test_versioned_registries.py`, with the
`isolated_registries` fixture): build `api(types=[_named_spec(iri,
"leftovers", "name", checks=(deny,))], routers={"boom/":
_failing_factory}, ...)`, expecting the `RuntimeError`; the claim is
gone (`iri not in registration._REPRESENTATIONS`), but `iri in
types._OPTIONS` and `iri in services.services`; then
`api(label=..., types=[_named_spec(iri, "leftovers", "title")])` (no
hooks) should build, and is refused today. The same with a failing
`TypeSpec.register(urls_func=_failing_urls, label=...)` then a corrected
one with other hooks. Fix: when the failed build (or registration) was
the type's first registrant, roll back its options (`_OPTIONS` and its
slug maps, or the version's) and its catalog entry with its claim; when
an earlier registration stands, restore that registration's options and
`entry.spec` (keep what each claim replaced, and put it back on
withdrawal).

<a id="same-value-equality-fallback"></a>
## same-value-equality-fallback: a value `_same_value` does not look inside is compared by its own `==`

`core.types._same_value` compares the values a hook closes over
type-strictly by looking inside the types it knows (tuples, lists,
`deque`s, sets, dicts and their subclasses, `defaultdict`, `ChainMap`,
`range`, `slice`, mapping proxies over a `dict`, `OrderedDict`,
`defaultdict` or `ChainMap`, `SimpleNamespace`, dataclasses (over a
`functools.partial`, `bytearray`, `array.array`, `datetime.date` or
`timedelta` too), Django's `LazyObject`s (by the value they wrap, their
instance state and a subclass's own `==`), `int`, `float`,
`complex`, `Decimal`, `str` and `bytes`). Anything else falls back to its
own `==`: a `collections.UserDict` (directly, or as one of a `ChainMap`'s
maps), a `bytearray` subclass that is no dataclass, or any other class.
There a loose `==` is accepted: `UserDict(a=1)` against
`UserDict(a=True)` is the same, and so is a `ChainMap` over each, while a
mapping proxy over a `UserDict` is refused (fail closed). So two hooks
closing over such values that differ only where that `==` does not look
are the same, and a version built again with the other one keeps the
first one's hooks without an error.

Proxies and wrappers are the way past the instance-state comparison: a
class that is no dataclass, with an `==` of its own that forwards to a
value it wraps, is compared by that `==` alone, so the wrapped value is
compared loosely and the wrapper's own state not at all. Django's
`LazyObject`s are no longer such a wrapper (`_same_lazy` compares the
wrapped value type-strictly, the instance state but the setup function,
and a subclass's own `==`, and finds no other the same when its class
redefines `_wrapped`, `_setupfunc`, `__getattribute__` or
`__getattr__`), but the proxies Django's `lazy()` builds
(`gettext_lazy`, `reverse_lazy`) are no `LazyObject` and still are: two
results of `f = lazy(g, int)` for a function `g` returning its argument,
`f(1)` against `f(True)`, are the same (their results are compared by
`==`). A `LazyObject`'s setup function is not compared (both are set up,
and the wrapped values decide), so a subclass with a method of its own
(other than those four) that calls its setup function again later, to
wrap a fresh value, may diverge from one found the same.
Cases proved the same today, though they differ:

- a pydantic `BaseModel` with an `Any` field, `M(x=1)` against
  `M(x=True)`, or with a private attribute set to `1` against `True`;
- a Django model instance against one of the same pk with another field
  (`User(pk=1, username="a")` against `User(pk=1, username="b")`);
- datetimes at the same instant in another timezone, or of another
  `fold` (a dataclass over `datetime` compares both), and datetimes whose
  `datetime.timezone`s have the same offset and other names, directly or
  in a dataclass over `datetime` (a `timezone`'s `==` compares offsets);
- a dataclass over `array.array("d")`, compared by `array`'s `==`: `0.0`
  against `-0.0` is the same (while one holding a NaN built again is not
  the same, which refuses a version built again with it);
- `memoryview(b"x")` against `memoryview(bytearray(b"x"))`;
- a callable object compared by its own `==` as an argument
  (`registration._same_argument`): a dataclass factory with `flag=1`
  against one with `flag=True`.

State hidden from the instance-state comparison is not compared either
(`_same_value`'s docstring), in these cases:

- state held outside the object: a guard whose `check` reads a dict keyed
  by `id(self)`, a frozen dataclass of no fields, is the same as another
  reading another value there;
- a function's `__globals__`: a hook reading a module global is the same
  as the hook a module executed again with another value of that global
  builds (name, closure, defaults and code are compared, not globals);
- a classmethod bound to a class whose metaclass `__eq__` calls two
  classes equal: the classmethod of a class defined again, reading another
  class attribute, is the same hook;
- a metaclass `__getattribute__` hiding `__dataclass_fields__`: the
  dataclass is then compared by its `==` alone, so one whose state is
  derived from an `InitVar` (`==` being `() == ()`) is the same as another
  built from another value.

Test (in `tests/test_versioned_registries.py`):
`_same_value(collections.UserDict(a=1), collections.UserDict(a=True))`
and `_same_value(collections.ChainMap(collections.UserDict(a=1)),
collections.ChainMap(collections.UserDict(a=True)))` are `True` today, as
is `_same_value` (or `_same_hook_code`, `registration._same_argument`) of
each pair above; under the fix below they are `False`, but for state held
outside the object or in a function's `__globals__`, which no comparison
of the values reads (those stay known limits), and for a dataclass over
an `array`, whose base's `==` the fix keeps (its items would need a
type-strict reading of their own). Fix: compare an allowlist
of types structurally (the ones above) and anything else only by
identity (`is`), as functions are. This refuses more URLconfs imported
again: any hook closing over a value of another class built afresh (a
`UserDict`, a `pathlib.Path`, a `datetime`, an app's own value object)
would be another hook, so the allowlist would need to grow (immutable
standard types compared by value) before it is safe to adopt.

<a id="same-slug-warning-lambdas"></a>
## same-slug-warning-lambdas: the same-slug replacement WARNING misses a swap between two lambdas of one scope

An unversioned registration replacing a type's hooks under the same slug
logs a WARNING unless every hook is the same
(`core.types.register_type_options`: `_same_hooks` with
`same=_same_hook_values`).
`_same_hook_values` compares a hook by its name (`__module__`,
`__qualname__`), the values it closes over and its defaults, not by its
code, so two different lambdas written in one scope with no cells (both
`build.<locals>.<lambda>`) are the same: replacing `lambda r, t, b, c:
True` with `lambda r, t, b, c: False` under one slug logs no WARNING.
What is registered is right (the replacement); only the WARNING is
missing. This predates the versioning work, which compares with
`_same_hook_code` (code included) on every path that refuses.

Test (in `tests/test_type_registration.py`, with `caplog`): register
`TypeOptions(checks=(allow,))` for `"tests://Lambdas"` under slug
`"lambdas"`, then `TypeOptions(checks=(deny,))` under the same slug,
where `allow` and `deny` are `lambda r, t, b, c: True` and `lambda r, t,
b, c: False` built by one function (`(lambda ...: True) if flag else
(lambda ...: False)`); no WARNING is logged today, one should be. Fix:
use `_same_hook_code` for the WARNING too.

<a id="deferred-routes-urlconf-module"></a>
## deferred-routes-urlconf-module: `ensure_hooks_loaded` imports a `ROOT_URLCONF` that is a module object

`tests/test_type_registration.py` run alone fails
`test_a_type_not_registered_at_import_is_served_once_the_database_is_back`,
on `develop` too: its `deferred_routes` fixture sets `ROOT_URLCONF` to a
module object (Django's resolver accepts one), and the test's POST is the
process's first call of `core.types.ensure_hooks_loaded` (through
`core.writes.write_hooks`), which passes it to `importlib.import_module`:
`AttributeError: module 'deferred_urls' has no attribute 'startswith'`.
In the full suite an earlier test has loaded the hooks, so the import is
skipped and the test passes. It predates the versioning work. Fix: in
`ensure_hooks_loaded`, import `ROOT_URLCONF` only when it is a `str` (a
module is imported already). Test: `uv run pytest
tests/test_type_registration.py` fails today and should pass; or, in a
test of `ensure_hooks_loaded` with its `_loaded` flag reset, a
`ROOT_URLCONF` that is a `ModuleType` should load without raising.

<a id="same-value-own-eq-cost"></a>
## same-value-own-eq-cost: a value's own `==` can cost exponential time on shared values

`core.types._same_value` compares each pair of values once within a
call (a pair found the same is remembered), so nested and shared values
cost it one comparison per distinct pair, and it does not call a
structural subclass's `__eq__` that is its base type's (a
`namedtuple`'s): it compares what it holds type-strictly instead. It
still calls a value's own `==` where that is part of the comparison,
and that `==` remembers nothing: on a value holding one child twice at
every level (`v = X(v, v)`, depth `n`, built twice) it costs `2 ** n`
comparisons, while registration compares hooks under `_OPTIONS_LOCK`.
That remains for:

- a dataclass, always compared by its own `==` too: the `__eq__`
  `dataclasses` generates compares its fields with their own `==`, so a
  dataclass holding one value twice at every level (`v = D(v, v)`)
  costs `2 ** n` (a chain of dataclasses costs its `==` quadratic time,
  a tree of distinct nodes `n log n`). Skipping the generated `__eq__`
  was tried and withdrawn: each guard it needed (a field unset, attribute
  hooks, a shadowing `__dataclass_fields__`, a field deleted from
  `__dataclass_fields__` after decoration) left another way to swap a
  value past it;
- a subclass of a type `_same_value` looks inside that defines its own
  `__eq__` (a `Counter`, an `OrderedDict`, a dataclass subclassing
  `dict`), compared by it too;
- a `deque` or `ChainMap` subclass, always compared by its `==` too
  (theirs reads it through methods a subclass may override);
- any other class with an `__eq__` that compares its children (an
  `attrs` class, a hand-written `__eq__`);
- a structural subclass whose MRO defines its own `__getattribute__`,
  `__getattr__` or `__class__`, whose `__eq__` is still called.

Test (in `tests/test_versioned_registries.py`): a dataclass `D(a, b)`
holding one value twice at every level, depth 30, built twice around a
leaf whose `__eq__` counts its calls (as `_Probe` does): `_same_value`
should stay within a linear bound of leaf comparisons; it exceeds it
today. The same with a `list` subclass whose own `__eq__` delegates to
`list.__eq__` (`v = L([v, v])`). Fix: remember the pairs a value's own
`==` found equal, which Python's `==` gives no hook for; or compare such
classes by their state alone where their `==` is known to read only
that state, which for a dataclass needs a field list no class or
instance can tamper with.

The comparison it does itself is linear in the distinct pairs but costly
per pair, about 10 µs a dataclass pair measured on one machine: each pair
walks its class's MRO again (`_slot_values` reading every class's own
attributes for its member descriptors, `_same_layout` asking
`_hides_state` of each class) besides its own `==`, its fields and its
`vars()`. A binary tree of 262,143 frozen dataclass nodes (depth 18)
built twice takes about 2.7 s, holding `_OPTIONS_LOCK` when it is a
hook's value. Fix: cache per class what those walks find, walked again
once the class changes (a reassigned `__slots__`, a descriptor deleted).

<a id="checked-write-json-equality"></a>
## checked-write-json-equality: a checked save compares a JSON field's values by `==`, so `1`, `1.0` and `true` are one value

A checked save (`ModelWorkflow.save_checked`, `.write`) refuses a save
that wrote other values than it checked (`CheckedBodyMismatch`),
comparing each field of `values` with the saved row's "as the field
stores both" (`ninja.workflow._same_field_value`): `==` of the values the
field prepares (`_prepared`: `to_python`, then `get_prep_value`). A
`JSONField` prepares a value unchanged, so the comparison is Python's
`==`, for which `{"flag": 1}`, `{"flag": 1.0}` and `{"flag": True}` are
equal, though JSON stores `1` and `true` differently and a CEL condition
types them apart. A route's `save` (or a `Model.save` override) that
writes `true` where `values` held `1` passes the field check; it is caught
only when `state_of` reads that member and the change alters a state (the
recomputed transitions then differ). The route's own save has to rewrite
the value, so no client can reach this alone; the docs now say how values
are compared (README "Your own models with workflow (ninja)",
`save_checked`'s step 4, `CheckedBodyMismatch`). Fix: for a `JSONField`,
compare type-strictly, recursing through lists and mappings so that
`bool`, `int` and `float` are told apart (as `core.types._same_value`
compares hooks' values), or compare `json.dumps(..., sort_keys=True)` of
both. Test: `_same_field_value(Resource, Resource(content={"flag": True,
"n": 1.0}), "content", {"flag": 1, "n": 1})` should be `False` (it is
`True` today); and, through `ModelWorkflow.write`, a test model with a
`JSONField` whose route `save` writes `True` where `values` held `1`
should raise `CheckedBodyMismatch`, nothing written or sent.

<a id="w011-lasting-database-error"></a>
## w011-lasting-database-error: W011 cannot tell a database not migrated yet from a lasting error on a migrated one

`scrud_django.E018` calls each version's document callables, and any
database error one raises (`DatabaseError`, or `InterfaceError`) is the
Warning `scrud_django.W011`, that version left out of the comparison
(`checks._placement`, `check_rbac_context_versions`). That is meant for a
callable querying a table `migrate` has not created yet, so that `migrate`
still runs; but a lasting SQL error on a migrated, reachable database (a
callable running `SELECT nosuchcolumn FROM scrud_django_resourcetype`) is
the same Warning: nothing of that version is compared, and `check`,
`runserver` and a deploy at the default `--fail-level` pass. The runtime
does not show it either when the callable is an `input_schema`, which is
not served (a `schema` callable's error surfaces at `type-json-schema`). A
fix that reports an Error once the database is settled (as `register_or_defer`
asks `registration.migrated_and_reachable` before choosing its log level)
must not block what W011 exists for:

* `migrate` on a fresh database (no table yet: W011);
* `makemigrations` for a model change whose migration is not written yet:
  a callable reading a column that migration adds fails on a database
  whose scrud migrations are all applied (a fix tried in this merge
  request was backed out for blocking it; a model change is visible to
  `MigrationAutodetector`'s changes, not to `scrud_migrations_pending`);
* `migrate --database <alias>` or `check --database <alias>`: judge the
  `databases` the check is run for (its `databases` keyword), not the
  default alias alone.

Tests (in `tests/test_versioned_rbac.py`): on the migrated test database,
a callable selecting a column that does not exist should be an Error (or
a W011 whose message says the database is migrated), and is a W011 today;
with the type database unreachable or unmigrated it stays W011; with a
model change whose migration is unwritten (an unapplied
`MigrationAutodetector` change) it stays W011; and run for another alias
only (`databases=["other"]`), a migrated default does not turn it into
an Error.

<a id="versioned-logs-name-no-version"></a>
## versioned-logs-name-no-version: deferred-registration and workflow-action logs do not name the API version

Two logs predate versions and name no version, though what they report
now depends on it:

* `registration.register_or_defer`'s three failure messages ("Could not
  register resource type %r ...") name the slug only, and its retry's
  success (`_retry_pending`'s "Registered resource type %r, which was
  pending.") names its key, the slug of an unversioned registration but
  the IRI of a version's. A version's registration is pending by IRI
  (`_PENDING_IRIS`) under the version's own slug, which may be another
  version's for another type: with the database down at startup,
  `api(label="v1")` and `api(label="v2")` both serving `tests://Post` as
  `posts` log two identical "Could not register resource type 'posts'"
  lines, and the later success line says neither which version's
  registration ran (the first's, `setdefault`) nor that the other was
  dropped (`_written`).
* `core.signals.WorkflowActionCall`'s failure log names the action, its
  kind, the type, the pk and the action kind, not `self.serving` or
  `self.audit`, though the action now runs under `serving_as` and
  `audit_as`: a `LookupError` from `served_slug` for a type the version
  does not serve, a version link's `NoReverseMatch`, or the `ValueError`
  of `serving_as`/`audit_as` (inside the same `try`) cannot be traced to
  a version.

Fix: add the IRI and the label (or "unversioned") to the three deferral
messages, and the slug, IRI and label to the success line; add the
serving and audit labels to the action's failure message. Tests (with
`caplog`): in `tests/test_type_registration.py`, two versions' deferred
registrations of one IRI under one slug log lines naming each label and
the IRI (identical today); in `tests/test_versioned_workflow.py`, an
action failing under `serving_as("v1")` logs `v1`.

<a id="withdraw-claims-stops-partway"></a>
## withdraw-claims-stops-partway: a claim that does not stand stops a failed build's rollback and hides its error

`api()` withdraws a failed unversioned build's claims
(`except BaseException: registration._withdraw_claims(claimed); raise`).
`_withdraw_claims` raises `AssertionError` at the first claim that does
not stand, so the claims after it are not withdrawn, and neither are the
row writes their registrations left pending on a database error
(`_DEFERRALS`), which exist to be dropped (run later, they would write
the failed schema over a corrected registration's row); and the
`AssertionError` becomes what `api()` raises, the error that failed the
build surviving only as its `__context__`. It needs a bug in the claims'
bookkeeping, or a test reset of `_REPRESENTATIONS` racing a build. Fix:
withdraw every claim that stands, collect those that do not, then raise
one `AssertionError` naming all of them chained from the build's error
(or log them at ERROR and raise the build's error). Test (in
`tests/test_versioned_registries.py`, with `isolated_registries`): a
build whose first claim is removed from `_REPRESENTATIONS` before its
router factory raises; the second claim should be withdrawn and its
pending row write dropped, and the factory's error should be what is
raised (or chained); today the second claim stands and an
`AssertionError` is raised.

<a id="api-bases-unreversed-root"></a>
## api-bases-unreversed-root: a routed API whose root does not reverse is left out of the API bases unlogged

`ui.branches.selection.api_bases_info` skips an API whose
`<namespace>:api-root` raises `NoReverseMatch` (`continue`), with no log
and nothing in its docstring. `find_mount` (the branch middleware: an
API's URLs are never mounted) and `prefix_problems`/`check_prefixes`
(`scrud_django_ui.W001`) rely on that tuple, so a published branch prefix
under that API's path is neither refused nor warned about, and requests
under it read the branch table. A version mounted at
`path("<str:tenant>/v2/", v2.urls)` is such an API: `reverse("scrud-v2:api-root")`
needs `tenant`. `scrud_django.E019` reports that URLconf as an Error, so
the case is caught at check time. Fix: log the skipped namespace (DEBUG or
WARNING) and say in the docstring that E019 covers it. Test (in
`tests/test_versioned_ui.py`, with `caplog`): a URLconf mounting a
version under a captured path parameter; `api_bases_info()` leaves its
base out and should log the namespace (it logs nothing today).

<a id="checked-create-stored-meanwhile-unlogged"></a>
## checked-create-stored-meanwhile-unlogged: a create's "stored meanwhile" 400 leaves no log, though it may be a route's bug

When a checked create's save updated the row its `values` name rather
than inserting it, `ModelWorkflow._check_inserted` answers the client's
`RequestFieldsInvalidError` (400, "A create cannot name the primary key
of a stored row") and logs nothing. Its docstring says the case cannot be
told from a route whose `save` inserts the key by `bulk_create` or raw SQL
and then saves that row again: a server bug answered as a client error
with no trace. A route whose `save` is `Model.objects.bulk_create([obj]);
obj.save()` answers every create naming a client-chosen key with that
400, rolled back, the logs empty. Fix: log at INFO or WARNING on
`scrud_django.errors` that a checked create of the model found the key
stored by the time its save ran (a concurrent create, or a save writing
it without `post_save`), naming the key's name, never its value. Test (in
`tests/test_model_workflow_write.py`, with `caplog`): a `Tag` create
whose `save` inserts with `bulk_create` and then saves; the 400, nothing
written, and a record on `scrud_django.errors` naming `Tag` and the key's
name (none today).

<a id="version-link-namespace-unlogged"></a>
## version-link-namespace-unlogged: a version's HTTP Schema Resource raises `ImproperlyConfigured` where its links log a `NoReverseMatch`

For a version, `ninja.routers._link_namespace` (the namespace a
describe-mode HTTP Schema Resource reverses its links in) calls
`ApiContext.full_namespace()` unguarded, so a version routed in no
namespace or in several (`scrud_django.E014`) makes it raise a bare
`ImproperlyConfigured`; `core.urls.versioned_namespace` logs the same
condition at ERROR on `scrud_django.urls` and raises `NoReverseMatch`,
and an unversioned API's `_link_namespace` falls back to its short name.
`ApiContext.reverse` raises the `ImproperlyConfigured` too (its docstring
now says so). E014 reports the misconfiguration, so this is consistency
and logging only. Fix: route `_link_namespace`'s version branch through
`versioned_namespace`, or catch, log and raise `NoReverseMatch` there,
and in `ApiContext.reverse`. Test (in `tests/test_versioned_links.py`,
with `caplog`): a version routed under two namespaces (as
`tests.version_twice_captured_urls` routes `twice-captured`): a
describe-mode HSR link of it
should raise `NoReverseMatch` with an ERROR record on `scrud_django.urls`;
it raises `ImproperlyConfigured`, unlogged, today.

<a id="unversioned-router-semantic-documents"></a>
## unversioned-router-semantic-documents: an unversioned router factory's documents overwrite scoped-rbac's by IRI, unchecked

An unversioned `ApiContext.register_documents(iri, schema=..., context=...)`
writes scoped-rbac's global `semantic` registries by IRI
(`semantic.register_schema(iri, schema, front_end="ninja")`,
`register_context`), with no check: not against a stored or computed type
served unversioned under that IRI (whose routes link its stored row's
documents, while `semantic/` then serves the factory's), and not against
another unversioned factory registering other documents for the same IRI
(the last one wins). A version refuses both
(`registration.claim_router_documents`: a factory registering documents
for a type the version serves through a type spec; and a version's
documents keep one slug per IRI). This predates versions. Fix: claim an
unversioned factory's documents as a version's are claimed (refuse a type
an unversioned spec registers, and another factory's other documents for
the IRI, by the by-value rule hooks use). Test (in
`tests/test_versioned_documents.py`, with its `semantic_registry`
fixture): register a stored spec of `"tests.Stored"` unversioned, then
`ApiContext(None, "scrud").register_documents("tests.Stored",
schema=lambda: {"title": "other"})`: it should be `ImproperlyConfigured`
and leave scoped-rbac's registries as they were; it registers the schema
today. The same with two calls for one IRI with different schemas.

<a id="outbox-signal-api-label"></a>
## outbox-signal-api-label: the outbox stores a signal's `api_label` as sent, unchecked

`scrud_django.outbox.receivers.store_event` writes the signal's
`api_label` keyword to `OutboxEvent.api_label` as it is. Every scrud
sender passes a checked label (`ModelWorkflow` and `Resource` saves send
`decision.api_label`, which `core.decisions.WorkflowDecision` checks with
`core.versions.check_api_label`; deletes send `audit_label()`, the
label `audit_as` or `serving_as` checked when it was set), but a signal sent by
other code is not: `scrud_post_delete.send(sender=..., instance=...,
pk=..., resource_type_uri=..., action="DELETE", api_label="x" * 70)`
reaches the column (stored on SQLite, which does not enforce the length;
a `DataError` on PostgreSQL), as does a label with a control character.
And a save's event reads the keyword, not the decision's `api_label`, so a
save sent with a decision for `"v1"` and `api_label="v2"` records `"v2"`.
Fix: in `store_event`, take a save's label from its decision when it has
one, and check the keyword (`check_api_label`; `None` allowed) before the
insert, logging and storing no event, or raising, for one it refuses.
Test (in the outbox tests, with the type recorded): the 70-character
`scrud_post_delete.send` above inside `transaction.atomic()` should
store no event with that label (it stores one on SQLite today), and a
save sent with a decision whose `api_label` is `"v1"` and the keyword
`"v2"` should record `"v1"`.

<a id="label-format-characters"></a>
## label-format-characters: audit labels and version namespaces take Unicode format characters, bidi overrides included

A version label matches `LABEL_PATTERN` (ASCII only). A write's audit
label (`core.versions.check_api_label`: `audit_as`, `ModelWorkflow.write`
and `.delete`, a `WorkflowDecision`'s) and a version's `urls_namespace`
(`is_short_namespace`) refuse control characters (`Cc`), lone surrogates
(`Cs`) and line and paragraph separators (`Zl`, `Zp`), but not format
characters (`Cf`): the bidi embeddings and overrides U+202A-U+202E and
isolates U+2066-U+2069, the zero-width space U+200B, the byte order mark
U+FEFF. No doc claims they are refused. A bidi override in an audit label
can make the label display as another (`"legacy\u202e0V"`) wherever the
outbox's `api_label` or a log is read. Fix: refuse the bidi controls
(and perhaps every `Cf`) in both checks, keeping labels like
`"legacy V0"`. Test (in `tests/test_core_versions.py`):
`check_api_label("legacy\u202e0V")` and
`ApiVersion("v1", urls_namespace="scrud-\u2066v1")` should raise
(`ValueError`, `ImproperlyConfigured`); both are accepted today, while
`check_api_label("legacy V0")` stays accepted.

<a id="reserved-context-reads-column-only"></a>
## reserved-context-reads-column-only: reads decide a reserved context by the `rbac_context` column, writes by every context

`ModelWorkflow.write` and `.delete` refuse a row whose `rbac_context`
column, or any context its governing `contexts_for` gives, is reserved
(`ObjectNotFound`, even to a superuser: `_stored_check`), and so do the
copies of `stored_check` in the README, `tests/own_models.py` and the
demo. Reads still decide by the column alone: scoped-rbac's `rbac_load`
(an own-model router's item GET; `access.stored_in_reserved_context`),
the core's object checks and lists (`core.requirements`, `core.lists`'
`_not_stored_in_reserved_context`, `core.resources`). For a model whose
contexts come from a relation, a superuser can then GET a row a write
calls missing: a `ChecklistItem` whose `Checklist` is stored in
`"__reserved"` (which only a write bypassing the front ends can store)
is read (scoped-rbac's object check drops the reserved context,
`usable_contexts`, and a superuser is allowed with none left), while
`tests.checklists.ITEM_WORKFLOW.write` and `.delete` raise
`ObjectNotFound`
(`tests/test_model_workflow_write.py::test_a_superuser_cannot_write_or_delete_a_row_whose_relation_is_reserved`).
A resource whose contexts are its column alone is unaffected. Fix: in the
core's object checks, refuse an object any of whose `contexts_for`
contexts is reserved, as the writes do, and propose the same to
scoped-rbac's `rbac_load` and `list_check` (upstream). Test (in
`tests/test_model_workflow_write.py`, or beside an own-model router of
`ChecklistItem`): an item GET built with
`rbac_load(ChecklistItem, CHECKLIST_ITEM, contexts_for=item_contexts)`,
by a superuser, of an item under a checklist in `"__reserved"`: it should
answer 404, as the write does, and answers 200 today.

<a id="studio-two-served-sources"></a>
## studio-two-served-sources: the studio decides "the version serves this type" in two ways

Bound to a version, the studio lists a type (its type browser, its
catalog, `registered_types`) when the version's built API declares it
(`ui.studio.views._version_slugs`: `built_versions()[label].scrud_specs`),
while its sample, preview and explain answers serve a type when the
version routes it (`answers.serves`, through `views._served_type`); the
type page and strip (`_registered_type`) need both. The two agree for
every type `api(label=..., types=[...])` serves. A type registered with
`TypeSpec.register(label=...)` and routed by hand inside a version's own
router (not through `types=`) is routed but not declared: the studio's
sample, preview and explain answer for it, while it has no listing entry,
type page or strip. It fails closed (the studio shows less, never another
version's type). Record only while hand-routed versioned scrud types are
not meant to be supported; if they are, decide on one source. Test (in
`tests/test_versioned_ui.py`): a URLconf whose version's router factory
mounts the routes of a spec it registered with `spec.register(label=...)`,
the UI bound to the version: the type browser should list the type and
its type page answer 200, as its sample answers (they 404 today), or all
of them should 404.

<a id="item-write-deferral-hook"></a>
## item-write-deferral-hook: `ItemRequestDefers` copies scoped-rbac's request check

scoped-rbac's `IsAuthorized.has_permission` lets an undetermined decision
through only for a GET or HEAD whose view defers to its object checks
(`AccessControlledAPIView.defers_to_object_checks`); it has no hook for an
item's PUT, PATCH or DELETE. So `scrud_django.drf.permissions
.ItemRequestDefers.has_permission` copies its body (the contexts a PUT's body
writes, the reasons it records, `drf_error`) to check an item route's
request with `list_request=True`, and `tests/test_upstream_drift.py`
`::test_is_authorizeds_request_check_is_what_item_request_defers_re_implements`
pins the names it uses. Fix: an upstream hook (say
`defers_to_object_checks` asked for every method, or a
`defers_item_request(request, view)` of the permission) that the subclass
overrides instead; then delete the copy and its pin. Test: the pin fails
when upstream changes the method; `ItemRequestDefers` should then override
only the hook.

<a id="validate-draft-post-save"></a>
## validate-draft-post-save: the studio's draft check misses refusals only the post-save check makes

`scrud_django.ui.studio.answers.validate_draft` asks a draft the write's
checks in a transaction that rolls back, but not the re-check of the stored
row (the post-save check). Since an item's request check defers a decision
it cannot make (#60), an update draft whose grant condition only the saved
content decides (`name == "ok"` with a draft that omits `name`, over a
stored `"ok"`) reads as accepted (`None`), while the write answers 403. It
fails closed (the write refuses); only the draft's answer is wrong. Fix:
save the draft inside the rolled-back transaction and ask `check_post_save`
of it, or ask the request check strictly there. Test: in
`tests/test_studio_*`, `validate_draft` of such a draft should answer the
403 problem; it answers `None` today.

<a id="own-model-drf-request-check"></a>
## own-model-drf-request-check: a DRF own-model view's item request check never defers

On DRF, an app's own model served by a `GenericViewMixin` view
(`tests.urls.NoteViewSet`) is checked by the `permission_classes` the view
sets, scoped-rbac's `IsAuthorized` as the README advises, whose item request
check is strict: before the lookup it reads `stored` as null, so a plain
condition reading `stored` (`stored.text == requester.iri`) is refused there,
the owner included, where ninja's own-model routes (`ModelWorkflow.covered`,
`.write`, `.delete`) decide it on the row. It fails closed. Its object check
reads the row as `stored` (`core.facts`: a governed model's workflow state,
else its `to_cel()`, else `{}`; run under `reading_stored`, a PUT's or
PATCH's under `writing_stored`, with `proposed` the body as sent), so the
`stored == null || ...` form no longer
opens its GET, PUT or DELETE (`tests/test_own_model_facts.py`
`::test_a_drf_own_models_object_check_reads_its_row_as_stored`,
`::test_a_drf_own_models_put_is_not_opened_by_the_unlooked_form`). A
post-save check an adopter's view makes after the write (scoped-rbac's
`recheck_saved`) reads null facts during the PUT, but runs only after this
object check has allowed: it can refuse more, never allow what it refused.
Test: give
`Note` a `to_cel()` (its `text` and `rbac_context`) and grant `http.GET` and
`http.DELETE` on `NOTE` in `""` with the DELETE conditioned on
`stored.text == requester.iri`; the owner's DELETE of a note whose text is
their IRI should answer 204, and answers 403. Fix: serve an `IsAuthorized`
of a `GenericViewMixin` view as `ItemRequestDefers` (as
`ItemRequestDefersMixin` does for scrud's viewsets; `GenericViewMixin`
already has `LockedWriteMixin`'s owed-object-check guard), which widens
what every adopter's view allows and needs the README's review note; or
document naming `ItemRequestDefers` in `permission_classes` as the opt-in,
with a test.

<a id="own-model-blocks-unmarked-writes"></a>
## own-model-blocks-unmarked-writes: scoped-rbac's blocks alone read `stored` as null in a write's checks

An own model served by scoped-rbac's ninja blocks alone (`rbac_load`,
`item_check`, `crud_router`), not wrapped in `ModelWorkflow.covered` and not
written through `ModelWorkflow.write`, has its PUT's (and PATCH's) request
and object checks made outside any of scrud's marks. During a request with
a body, such a check reads `stored` and `proposed` null (`core.facts`: its
resource may be the body), so `stored == null || stored.title ==
requester.iri` on `http.PUT` is true for every holder of the grant, and any
of them may write any row. The spec allows it ("with `stored` and
`proposed` wherever the block supplies them"), and the README warns against
the form there; a plain `stored.title == requester.iri` fails closed. A GET
or DELETE is not open: a body-less request's check reads the row it is
given as `stored`. Test: on `tests.own_model_urls`, grant `http.GET` on
`ARTICLE` and its list and `http.PUT` on `ARTICLE` in "a" under that form,
and call `rbac_load(Article, ARTICLE, post_save_checked=True)` (no
`covered`) with a non-owner's PUT of an article titled with another
user's IRI: it should raise `AccessDenied`, and returns the article. Fix:
read a check whose resource is a model instance as a check of that stored
row (`_as_read`) whatever the request carries, once scoped-rbac's
post-save check, which is given the saved row, can be told apart (it
would read the saved row as `stored`).

<a id="facts-projections"></a>
## facts-projections: scrud's own projections read as `stored` in GET checks

Some projections scrud builds are read by `http.GET` checks as `stored`:
`_readable_conflicts` and `push_changes` in `ui/branches/sync.py` (the
`_onto` projections) and `may_preview_context` in `ui/studio/page.py` (a
synthetic `{"rbac_context"}`). This is inconsistent with the after-push
preview's `_mark`, which reads null through `reading_unstored`. It is not an
escalation. Test: a `stored.x` GET condition and a push whose projection
has `x` differently from the stored row; the conflict list and the preview
should read the same facts, and read different ones.

<a id="facts-body-as-stored-on-get-delete"></a>
## facts-body-as-stored-on-get-delete: a request body passed as the resource to a GET or DELETE check reads as `stored`

The rule is method-based: an app's own leaf or DRF permission that passes a
DELETE or GET request body as the resource reads it as `stored`. Test: a
leaf that checks `http.GET` on the body of a DELETE under a `stored.x`
condition; it reads the body's `x` where it should read null.

<a id="facts-record-first-request"></a>
## facts-record-first-request: the write record lives on the first request that created it

The record lives on the first request that created it, so copies made
earlier do not share its marks. Test: copy the request before `record_write`
and check on the copy inside the write; it reads null facts where the
write's own checks read the record.

<a id="refusal-reasons-to-non-readers"></a>
## refusal-reasons-to-non-readers: routes outside scrud's own send a refusal's reasons to non-readers

A refusal carries its `reasons` (the messages of the requester's conditions
that refused it, #60) only to a requester who may read the item, on scrud's
routes: the resource routes (`core.resources.item_refusal`, DRF's
`refusal_shows_reasons`), the UI's item pages and the studio's answers,
`GenericViewMixin` views and `ModelWorkflow`'s own-model writes
(`covered(item=True)` hooks, `write`, `delete`). Routes scrud does not
wrap still send them to anyone they refuse, a non-reader included, on both
front ends alike (not a regression: they did so before #60):

- an app's own ninja routes whose scoped-rbac `rbac_load` or `item_check`
  hooks are not wrapped in `ModelWorkflow.covered`;
- scoped-rbac's `crud_router`;
- scoped-rbac's Role and RoleAssignment routes (`roles/`,
  `role-assignments/`), on DRF and on ninja.

A PUT refused at the request check, before the lookup, by a condition with
a message tells a writer who may not read the row that message. Test:
`tests/test_refusal_reasons.py::test_scoped_rbacs_role_routes_tell_non_readers_nothing`
(strict xfail): a writer in context "a" without `http.GET` on roles PUTs a
role there; both front ends answer 403 with the message in `reasons`, and
should answer without it.

<a id="refusal-record-accessor"></a>
## refusal-record-accessor: scrud reads scoped-rbac's record of reasons through a private function

`scrud_django.core.refusals.record_kept` (the list and readability filters'
`core.requirements.meets_object_checks`) saves the record of reasons a
request holds (`access.record_reasons`) and restores it once the filter's
checks end. It needs the record as scoped-rbac holds it, deferred reasons
(a function) not yet computed. scoped-rbac 0.13 has no public reader of
that: `access.recorded_reasons` computes deferred reasons when it reads
them. So scrud reads the private `access._recorded`, pinned by
`tests/test_upstream_drift.py::test_scoped_rbacs_recorded_is_what_record_kept_saves_and_restores`.
Should `_recorded` go, `record_kept` falls back to `recorded_reasons`,
which computes the deferred reasons at the filter's start: outside the
block of the facts their conditions read (`core.facts`), so they can name
conditions that did not refuse, or miss one that did. Fix upstream: a
public reader of the record as held (or `record_reasons` / a context
manager that saves and restores it); then use it here and drop the pin.

<a id="stored-definitions-with-reserved-names"></a>
## stored-definitions-with-reserved-names: a `TypeDefinition` stored before the reserved fact names declares one

Writes of a `TypeDefinition` whose schema has a top-level property named like
a fact (`requester`, `action`, `stored`, `proposed`, `prior_states`,
`transition`) are refused (400), and `scrud_django.W013` warns of code types
that declare one, but a definition stored before that release is neither
refused nor reported: grant conditions read the fact in place of its field.
Suggested fix: a database check over the stored definitions' schemas (as
`check_stored_workflow_policies` does for policies), warning per type and
property. Test: store such a definition directly, run `manage.py check
--database default`, and expect a warning naming it.

<a id="deferral-keyed-on-method"></a>
## deferral-keyed-on-method: a grants leaf built inside `checking_item_request` defers with no paired object check

Whether a request check passes an undetermined decision is keyed on the
request's method and a context variable
(`core.requirements.defers_undetermined`: inside `checking_item_request`,
for a GET, HEAD, PUT, PATCH or DELETE), not on the check being the route's
own request check paired with an object check. A `GrantsLeaf` that an
app's hook builds and asks while the block is open (a `TypeOptions` check,
say, asking the grants of another type or of the body) passes undetermined
decisions too, though nothing pairs an object check with it, so a grant
conditioned on `stored` (or on a field the request lacks) allows there.
Fix: mark the deferring leaf itself (the route's requirement, entered by
`checking_item_request`) rather than every `GrantsLeaf` asked inside it, or
reset the variable around app hooks. Test: register a type whose request
hook builds a `GrantsLeaf` for another type and asks its `has_permission`
during an item PUT, with that type's `http.PUT` grant conditioned on
`stored.owner == requester.iri` for a non-owner; the hook's check should
refuse, and allows today.

<a id="item-request-defers-unguarded"></a>
## item-request-defers-unguarded: `ItemRequestDefers` on a view outside scrud's mixins owes nothing

`scrud_django.drf.permissions.ItemRequestDefers` marks the object check
owed (`owe_object_check`) when it passes an undetermined decision, and only
`LockedWriteMixin.dispatch` refuses a response with the check still owed
(`refuse_owed_object_check`). A view that uses the permission class without
scrud's mixins (an app's `GenericViewSet` naming
`permission_classes = [ItemRequestDefers]` and defining
`resource_type_iri_for`, its item actions named `retrieve`, `update`,
`partial_update` or `destroy`) gets the deferral and no guard: a `retrieve`,
`update` or `destroy` that answers without `get_object()` answers what the
grants never allowed. Fix: refuse in `ItemRequestDefers.has_permission`
unless the view is one of scrud's (`LockedWriteMixin`), or move the guard
into the permission (a `finalize_response` check registered on the view).
Test: a `GenericViewSet` with `ItemRequestDefers` and a `retrieve` that
returns a fixed body without `get_object()`, under a `stored`-only GET grant
for a non-owner; it should refuse (403 or `ImproperlyConfigured`) and
answers 200 today.

<a id="dispatch-clears-owed-object-check"></a>
## dispatch-clears-owed-object-check: a nested dispatch on the same request erases the outer owed mark

`LockedWriteMixin._dispatch` clears the owed-object-check flag on entry
(`settle_object_check(request)`), and the flag lives on the underlying
`HttpRequest`. A view that dispatches another scrud view in process on the
same `HttpRequest` (its `as_view()(request._request, ...)`) after its own
request check deferred erases the outer view's mark, so the outer view can
answer without its object check and not be refused. Fix: keep the owed
marks per dispatch (a stack, or a token the dispatch owns), saving the outer
mark on entry and restoring it on exit. Test: a view whose `retrieve`,
under a `stored`-only grant for a non-owner, dispatches a scrud viewset on
`request._request` and then answers 200 without `get_object()`; it should
raise `ImproperlyConfigured`, and answers 200 today.

<a id="request-fields-default-hook"></a>
## request-fields-default-hook: scrud installs its `REQUEST_FIELDS` hook by writing scoped-rbac's `conf.DEFAULTS`

scoped-rbac has no public way for an app to supply a default for
`SCOPED_RBAC["REQUEST_FIELDS"]`: a hook setting resolves to the last
settings source naming it, else to `scoped_rbac.conf.DEFAULTS`. So that every
install supplies the operation's facts without setting anything (a project
leaving it out would otherwise let a body set a fact),
`scrud_django.apps.install_request_fields_default` writes
`conf.DEFAULTS["REQUEST_FIELDS"]` when the app is ready and drops the
resolved settings (`conf.RESOLVED_SETTINGS = None`). Should scoped-rbac rename
`DEFAULTS`, stop reading it for hooks, or cache the resolved default
elsewhere, an unset setting would resolve to scoped-rbac's
`default_request_fields` again: conditions would read none of the facts but
`requester`, and a body's field named like one in its place, and
`scrud_django.E020` would report that hook (it does not extend scrud's) on
a project that configured nothing, with a hint to leave the setting unset
that no longer helps. The pin
`tests/test_upstream_drift.py::test_scoped_rbacs_defaults_are_where_scrud_installs_its_request_fields_hook`
fails first. Fix: an upstream API to register a hook's default (say
`conf.register_default("REQUEST_FIELDS", ...)`), then call it and delete the
write and its pin. Test: the pin.

<a id="own-model-drf-owed-object-check"></a>
## own-model-drf-owed-object-check: a GenericViewMixin write that skips `get_object()` is decided by the request check alone

DRF's `GenericViewMixin` views have no guard for a skipped object check, as
scrud's own viewsets have (`ItemRequestDefers` marks the object check owed
and `refuse_owed_object_check` raises `ImproperlyConfigured` when it never
runs). An `update` or `destroy` override that looks its row up without
`get_object()` (`Note.objects.get(pk=slug)`) runs no object check, so the
request check decides alone, and it reads `stored` as null: under its
`after_the_lookup` for a PUT or PATCH (`stored` null, `proposed` the body,
since 9e7e6e8), and as a check outside any block for a DELETE (null facts,
already so at e595985). A grant of `stored == null` (or
`stored == null || ...`, `stored == null && proposed.text == "x"`) then
lets every holder write or delete any row: a PUT answers 200 and the row is
overwritten. The README's caveat on that form names `GenericViewMixin`
views as safe only where their object check runs. Fix: extend the
owed-object-check guard to `GenericViewMixin` (mark the object check owed
when the request check passes a PUT, PATCH or DELETE, and refuse a response
that settled none, as `LockedWriteMixin` does for `ItemRequestDefers`), or
run the request check of a PUT or PATCH with `before_the_lookup` innermost
for the checks it covers (`stored` unknown: a condition reading it refuses
at the strict request check), and give a DELETE's request check the same.
Test: a `GenericViewMixin` view (`tests.urls.PatchableNoteViewSet`) whose
`update` does `Note.objects.get(pk=slug)`, sets `text` from the body and
saves, under `IsAuthorized`; grant `http.GET` and `http.PUT` on `NOTE` in
`""` conditioned on `stored == null`; a PUT of `{"text": "x"}` should
answer 403 (or `ImproperlyConfigured`) with the row unchanged, and answers
200 with the row overwritten (reviewer probe `test_zz_probe_r3.py`, round 3
of `own-model-stored-in-object-check`).

<a id="facts-same-type-other-row"></a>
## facts-same-type-other-row: a write's body is `proposed` in a check of its type and action on another row that tells no pk

A write's facts reach only the checks of its own action, type and item
(`WriteFacts.covers`, since 9e7e6e8), but a mark that knows no item, or a
check whose resource tells none, cannot tell the write's row from another
of its type. In DRF `GenericViewMixin`'s request check (`after_the_lookup`
with no pk: the row is not looked up yet), an app's permission class that
checks the request's action on the view's type for another row (a model
instance of another pk) reads that row as `stored` and the write's body as
`proposed`; in the object check (`writing_stored` with the object's pk), a
check of the same type and action on a mapping or `None` reads the object's
facts likewise. So `proposed.text == "pwn" || ...` on another row passes
there when the write's body says `"pwn"`. Ninja's covered routes have the
same shape (`after_the_lookup` with no pk before the lookup, and with the
row's pk after it, a check of a mapping counting as the item's). The
object check of a model instance of another pk reads null facts and
refuses. Fix: give the request check's mark the pk the URL names (the
view's `lookup_url_kwarg`, the covered `lookup`) so a check of a model
instance of another pk is not covered, and have checks of other rows name
them (a model instance, not a mapping), or refuse to cover a mapping or
`None` in a mark that knows its item. Test: `tests.urls
.PatchableNoteViewSet` with `permission_classes = [IsAuthorized,
SameTypeOtherRow]`, where `SameTypeOtherRow.has_permission` asks
`access.may_act_in(request, Permission(<the request's action>, NOTE), "",
<another Note>)`; grant `http.GET` and `http.PUT` on `NOTE` in `""`
conditioned on `proposed.text == "pwn" || stored.text == "mine"`; a PUT of
`{"text": "pwn"}` to the note "mine" should be refused by the app's check
of the other note, and answers 200 (reviewer probe `test_zz_probe_r3b.py`,
round 3 of `own-model-stored-in-object-check`; its object-check variant,
of a model instance, answers 403).

<a id="my-work-cost"></a>
## my-work-cost: my work evaluates grants row by row

`my-work/mine/` reads every row of the served family types, newest first, and
evaluates the requester's grants and each type's workflow on each one in
Python, at most `SCRUD_MY_WORK_MAX_ROWS` rows (`complete: false` beyond). Its
cost grows with the rows examined, not the rows listed. Pushing the
evaluation down, or keeping a table of who can act on what, belongs to the
generated-tables track (S8), which this measurement feeds. Measure:
`uv run pytest tests/test_my_work_bench.py --run-bench -q -s` (one family of
N instances across three types, the README's Participant grants, one in ten
assigned to the requester).

SQLite (in memory), 2026-12-08, this machine, the rows seeded through
`save()` (with their `ResourceContext` rows). Before, the readability check
built the requester's policy afresh for each row, and the moves read the
type and its workflow policies for each row; after, each is built or read
once per request:

| rows | listed | before: seconds (rows/s) | after: seconds (rows/s) |
|------|--------|--------------------------|-------------------------|
| 1000 | 100 | 3.02 (332) DRF, 3.22 (311) ninja | 0.27 (3679) DRF, 0.25 (3935) ninja |
| 10000 | 1000 | 54.27 (184) DRF, 59.16 (169) ninja | 2.11 (4749) DRF, 2.40 (4171) ninja |

Before, the rate fell as rows grew; after, it does not fall: the cost left
is the evaluation of each row.

PostgreSQL 14 (in Docker, CI's uv image), 2026-12-08, this machine, after:

| rows | listed | seconds (rows/s) |
|------|--------|------------------|
| 1000 | 100 | 0.37 (2675) DRF, 0.42 (2404) ninja |
| 10000 | 1000 | 2.37 (4211) DRF, 4.19 (2389) ninja |

<a id="may-act-own-models"></a>
## may-act-own-models: moves of an app's own models are not answered

`may_act` answers for scrud `Resource`s, which is what families hold. An
app's own model governed by `core.transitions.govern` (`ModelWorkflow`) has
its state and policy elsewhere and is not answered: a `may_act` over it has no
content to read. Test: `govern` a model, grant its transition, and ask what
the user may do; there is no function to ask.

<a id="my-work-all-work"></a>
## my-work-all-work: no all-work view for superusers

`my-work` asks a user's grants alone (`grants_only`), so a superuser sees the
moves their grants give them, not all the work. An all-work view (what a
superuser's write could move), with a UI for my work and for it, is later work.
Test: a superuser with no grants asks `my-work/mine/`; the list is empty today.

<a id="action-notification-digest"></a>
## action-notification-digest: one write can email one user several times

Each `ActionRun` is sent on its own (`scrud_django.outbox.sending`), so a
write that triggers several runs naming the same user sends that user
several emails: two action policies for one type and context, two rules of
one policy that both match (`{"enter": "*"}` and `{"enter": "awaiting"}`),
or, once states may overlap (#40), one `{"enter": "*"}` rule entering
several states. Each email is right on its own; nothing batches them (spec
`2026-12-12-action-policies-design`, non-goals: no digests). The test that
would expose it: on the action family of `tests/fixtures.py`
(`flow_type`, `participant`, `store`), store two `ActionPolicy` resources
for the type in "org", each with an `email` rule `{"enter": "awaiting"}`
whose `to` names the assignee of `awaiting`, submit a checklist into
`awaiting`, and call `send_actions()`: `mail.outbox` holds two emails to
the assignee today; a digest would send one.

<a id="action-shared-state-names"></a>
## action-shared-state-names: `only_if_may_act` counts an exit out of a same-named state in another context

With `only_if_may_act`, the sender keeps a recipient when an exit whose
`from_state` is the state entered is answered yes or depends
(`scrud_django.outbox.resolution.resolve_recipients`, `_may_move_on`). The
exits come from `may_act_on`, whose `Moves` merges the exits of every
context the instance is in, and a `Move` names no context. So for an
instance in "org" and "legal" whose two policies both name a state
`awaiting`, an exit out of legal's `awaiting` counts for a run that entered
org's (spec §4 step 5: accepted, filtering by `from_state` rather than
adding a context to `Move`). The test that would expose it: a resource in
"org" and "legal", each context with its own flow having a state
`awaiting` but different transitions out of it; a user whose grants allow
legal's exit and, in "org", only an in-place edit (so that the move is
answered depends there rather than no); an `ActionRun` in "org" entering
`awaiting` with `only_if_may_act` and a `to` naming that user. Today the
user is emailed; with a context on `Move` (or exits asked per context) they
would be dropped.

<a id="action-policy-lookup-cost"></a>
## action-policy-lookup-cost: every `Resource` write decided under a workflow reads every stored action policy while the outbox is installed

`scrud_django.outbox.recording.record_action_runs` runs for every
`scrud_post_save` of a `Resource` that carries a decision. A decision with
no context (a type no workflow policy applies to) returns before any
query; any other (a type under a workflow, stored policy or settings
default) calls `stored_action_policies`, which reads the `ActionPolicy`
type row and then every stored `ActionPolicy` resource, filtering them by
`resource_type` and `rbac_context` in Python (JSON querying differs on each
database). Only the query can tell whether a policy exists, so a write of
a type under a workflow with no action policy pays two queries, and the
rows read grow with the policies of every type. Nothing caches the lookup.
A cache would have to be keyed so that a policy write is seen by the next
write, in every process (a per-process cache cleared by the policy's own
`scrud_post_save` misses other processes' writes); a column or an index for
the policy's type would bound the rows read. The test that would expose
it: with the outbox installed and N `ActionPolicy` resources stored for
other types, wrap in `django_assert_num_queries` a `ResourceRegistration`
save, in "org", of a type that a workflow policy governs there (so its
decision has that context) and that has no action policy: it makes two
queries more than without the outbox's receiver, and reads all N policy
rows. (A type with no workflow makes none,
`tests/test_action_recording.py::test_a_decision_in_no_context_makes_no_query`.)

<a id="action-run-check-constraints"></a>
## action-run-check-constraints: an `ActionRun` row's fields are not constrained together

`ActionRun` (`scrud_django/outbox/models.py`) relies on the sender to keep
its fields in step: `claim` and `claimed_until` set exactly while `status`
is `sending`, `finished_at` set exactly when it is `done`, `skipped` or
`failed`, `reason` one of the skip reasons and set only on a skip. No
database `CheckConstraint` says so, and `reason` has no `choices`. A row
written otherwise (by hand, a migration, the admin) can be stuck: a
`sending` row with a NULL `claimed_until` is never claimable
(`sending._claimable` asks `claimed_until < now`, which NULL never is), so
it is neither sent nor failed, ever. The test that would expose it: create
an `ActionRun` with `status="sending"`, `claim="x"`, `claimed_until=None`,
and run `send_actions()` (again after `ACTION_LEASE`): it returns 0 and the
row stays `sending`. A fix: a `CheckConstraint` (`status = 'sending'` iff
`claimed_until IS NOT NULL`, the finished statuses iff `finished_at`) with
its migration, `choices` on `reason`, and `_claimable` treating a `sending`
row with no lease as expired.

<a id="action-kind-protocol-check"></a>
## action-kind-protocol-check: a configured action kind is checked late, and one bad path breaks every kind

`scrud_django.E022` checks that `SCRUD_OUTBOX["ACTION_KINDS"]` maps names to
dotted paths, not what they name. A class lacking `validate` or `deliver`
fails only when used: writing a policy that names it raises
`AttributeError` (a 500, not the 400 `action-policy-invalid`), and every
run of it fails each attempt until `failed`. `kinds.action_kinds()`
imports and instantiates every configured kind at once, so one path that
does not import (or a constructor that raises) makes `kind_named` raise
for every kind, `email` included: no policy can be written and no run
sent. The test that would expose it: with `ACTION_KINDS = {"email":
"scrud_django.outbox.kinds.EmailKind", "bad": "tests.nowhere.Kind"}`, POST
a valid email policy: it answers 500 (`ImportError`) rather than 201; and
with a `"half"` kind whose class has no `deliver`, `manage.py check` reports
nothing. A fix: an Error check importing each path and asking for
`validate` and `deliver`, and `action_kinds` building each kind on its own
(a kind that fails to build is that kind's failure, logged, not the
others').

<a id="action-policy-stored-malformed-check"></a>
## action-policy-stored-malformed-check: no check reports a stored action policy malformed outside the API

A policy written through the API is validated by its `prepare_write` hook,
but one stored otherwise (`ResourceRegistration`, the admin, a migration,
a fixture, or stored before a validation rule existed, such as the refusal
of unknown rule keys) is met only when a write triggers it: recording
skips a malformed rule with a WARNING per write
(`recording.record_action_runs`), ignores an unknown key, and a `to` that
no longer compiles gives no recipient with a WARNING per run. The database
checks say only that a rule's kind is unknown (`W016`) or its type
unregistered (`W017`). The test that would expose it: store, with
`ResourceRegistration.register`, an `ActionPolicy` whose `rules` is
`["junk"]` (or whose rule's `to` is `"(("`, or which has
`only_if_may_acts`): `manage.py check --database default` reports nothing
for it. A fix: a database Warning running the policy's own validation
(`prepare_action_policy_write`, without the resource-type change check)
over each stored policy, naming it and the field.

<a id="action-send-command-report"></a>
## action-send-command-report: `scrud_outbox_send` reports only finished runs, and a lost claim is silent

`manage.py scrud_outbox_send` prints `send_actions()`'s count, the runs it
finished (done, skipped or failed). A run whose attempt failed and is
`pending` again is not in it, so a sender failing every run prints "Sent 0
action runs." exactly as an idle one does (the failures are logged at
WARNING, which a cron job's output may not carry). And when a sender's
claim was taken over (its lease expired mid-run), `sending._update` and
the lease renewal in `_work` change no row and say nothing: the run's
outcome is the new sender's, but nothing tells an operator that leases
expire mid-run (`ACTION_LEASE` too short, or a hung kind). The test that
would expose it: with the `recording` kind raising for the only recipient,
`call_command("scrud_outbox_send", "--actions-only")` prints "Sent 0 action
runs." with no mention of the failed attempt; and
`test_a_lease_lost_mid_run_leaves_the_status_to_its_new_sender` logs no
WARNING. A fix: `send_actions` returning (or the command printing) counts
of done, skipped, failed and retried runs, and a WARNING naming the run
when an update finds its claim gone.

<a id="type-routed-lookup-error"></a>
## type-routed-lookup-error: `type_routed` reads any `LookupError` as "no route"

`scrud_django.core.urls.type_routed` returns `False` for `NoReverseMatch`
and for any `LookupError`, meant for `_type_route`'s "the serving version
does not serve this type". `LookupError` is also `KeyError` and
`IndexError`, so a bug in `_type_route` or in a registry it reads (a
`KeyError` from a missing entry) reads as "no route": the outbox's `href`
is silently `None`, the email carries no link, and nothing is logged. The
test that would expose it: monkeypatch `scrud_django.core.types.route_name`
to raise `KeyError("bug")` and call `type_routed(row, "detail", key=1)`: it
returns `False` rather than raising. A fix: a `LookupError` subclass of its
own for "not served by this version", raised by `_type_route` and caught
alone.

<a id="action-email-template-cost"></a>
## action-email-template-cost: an email template's loops are unbounded

The email kind's engine lacks the built-ins whose output an argument
alone makes unbounded (`{% lorem %}`, `ljust`, `rjust`, `center`,
`stringformat`, `floatformat`; `kinds._bounded_engine`), but nested
`{% for %}` loops still multiply: `{% for a in "xxxxxxxxxx" %}` nested
eight deep runs 10^8 iterations from a body of a few hundred characters,
holding the sender (and, past `ACTION_LEASE`, its lease) and building a
large message. Whoever may write an `ActionPolicy` (an administrative
grant) can do it. The test that would expose it: validate a body of eight
nested loops over a ten-character literal: `EmailKind().validate` accepts
it, and rendering it takes minutes. A fix: refuse loops over literals (or
nesting deeper than a few levels) at validate, and cap the rendered size
(render into a bounded buffer, failing the delivery past it).

<a id="flow-adoption-scope"></a>
## flow-adoption-scope: a flow's adoption checks every domain type in every context it is used in

Adopting a revision of a domain-form `WorkflowPolicy` (a flow, #70)
checks, in each context a role naming the flow is assigned in, every
instance of every type in the flow's domain
(`scrud_django/core/adoption.py`, `_check_domain_adoption`), as spec
`2026-12-16-workflow-policies-by-role-design` §5 says. The contexts and the
types are taken apart: a context is in because some grant there names the
flow, on whichever type. So when a flow's domain is wider than the types
its grants are on (a whole family, while each type's grants name its own
flow), an instance governed by another flow, in none of this flow's
states, refuses the adoption. The README says to give a flow the domain of
the types it governs.

Test: two flows over the family `F` (domain `[F]`), "Simple" (states read
`done`) and "Review" (states read `step`); a role in "acme" naming Simple on
`F/todo` and Review on `F/release`; a `F/todo` instance in "acme" in a
Simple state. Adopting a revision of Review answers 409, listing the to-do
list. A fix would check, per context, only the types the grants naming the
flow there are on (the `(type key, context)` pairs of `roles_naming`'s
grants; a `"*"` type key, or a settings default, keeping every domain type).

`scrud_django.W018`'s suppression is as loose (`flows.flow_used_in`): an
action policy for a type in a context is not reported when a role assigned
there names a flow covering the type, though the role's grant naming it may
be on another type, so no grant there can make the policy's rules fire.
Test: a flow over `[F]`, a role in "acme" naming it on `F/release` only,
no workflow policy for `F/todo`, and an action policy for `F/todo` in
"acme": W018 says nothing for it. The same pair-scoped fix applies.

<a id="flow-adoption-cost"></a>
## flow-adoption-cost: adopting a flow used in every context scans every context, under the global type lock

When a role naming a flow (#70) is assigned in `"*"`, or a settings
default names it, `contexts_using` answers `ALL_CONTEXTS`, and the adoption
of the flow's revision (`scrud_django/core/adoption.py`, around lines
288-305) first finds every context any instance of a domain type is in
(`_every_context`: the distinct `ResourceContext` contexts, the resources
without a context row read whole, and every row of every governed own model
of the domain types scanned through its default manager), then runs one
stranded-instance scan per type and context (`stranded_resources` and
`stranded_rows`, the latter scanning the model's rows again for each context
before locking them, around line 529). All of it runs under the
`WorkflowPolicy` type lock (`lock_workflow_policy_type`), which every
policy write and every adoption, of any type, takes: a large deployment's
adoption holds every other policy write for as long as types x contexts
scans take. The test that would expose it: a flow over two types named by a
role assigned in `"*"`, instances in 50 contexts, and an own model governed
under one type with rows in them; count the queries of the adoption (with
`CaptureQueriesContext`): they grow with types x contexts, and the own
model's table is read once per context. A fix: scan each type once, grouping
its instances by context (one query per type, the rows' contexts read
once), or check only the contexts holding instances of each type.

<a id="flow-gathering-cost"></a>
## flow-gathering-cost: a write under a plain grant reads the writer's role assignments again

The write check (`core/workflow.py`, `_flows_by_context`) finds the
writer's flows (#70, `flows.requester_flows`), which reads their role
assignments a second time (scoped-rbac read them to build the merged
policy) and checks each role's definition again. It is skipped where
`flows.may_name_flows` answers no from the merged policy, but that answers
yes wherever an allow-all node stands on the way (a plain grant, or a
superuser's policy): merging drops the conditions beside an allow-all node,
so a flow grant there may have been dropped. So every write by an
authenticated non-superuser holding a plain grant on the type costs one
`RoleAssignment` query more than before #70, in an app with no flow at all.
The test that would expose it: `test_write_without_flows_reads_no_grants_again`
of `tests/test_flow_writes.py` with the writer's grant a plain
`{"http.PUT": [NOTE]}`: the PUT reads `scoped_rbac_roleassignment` twice, a
GET once. A fix needs what scoped-rbac read (the unmerged grants of the
request's policy, kept on the request), or an indicator of whether any role
or settings default names a flow, kept in step with role writes across
processes; both are design changes.

<a id="flow-delete-role-race"></a>
## flow-delete-role-race: a flow's delete can race a role write naming it

The delete of a domain-form `WorkflowPolicy` is refused while a stored role
names it (`policy_revisions.refuse_delete`, `flows.roles_naming`), checked
under the `WorkflowPolicy` type lock. Role writes are scoped-rbac's and take
no scrud lock, so a role saved naming the flow between the check and the
delete's commit is not seen: the flow is deleted and the role's grant
names nothing (it allows nothing, fail closed, and `scrud_django.W023`
reports it afterwards). The test that would expose it (on PostgreSQL or
MySQL, two connections): open the delete's transaction past
`refuse_delete`, save a role naming the flow on another connection, commit
both: the flow is gone and the role names it. A fix needs a lock role writes
take too (a scoped-rbac hook, follow-up `role-policy-validator-hook`), or
a re-check after the delete in the same transaction under a lock on the role
table.

<a id="only-if-may-act-cross-flow-depends"></a>
## only-if-may-act-cross-flow-depends: a recipient is counted for a type-bound run through a flow's grant

An action run's `only_if_may_act` keeps a recipient with a move out of the
trigger's states under the run's policy that is not answered no
(`outbox/resolution.py`, `_may_move_on`; `Move.policy` `None` for a
type-bound run). `may_act` answers a type-bound move with the recipient's
flows in the context asked as the body would decide them
(`_Possible.any_of`): a flow grant allowing any one of that flow's
transitions from the content's states makes the type-bound move "depends",
though no body making that move under the type-bound policy is a transition
the flow grant allows. So a recipient holding only a flow's grant receives
the type-bound policy's runs. The test that would expose it: the "quick"
flow of `tests/test_flow_writes.py` and the type-bound "Review & approve"
policy for `tests://Note` in "acme"; a recipient holding only
`flow_grant(["close"], QUICK_URN)` in "acme"; a note in "filling".
`may_act_on(recipient, note, grants_only=True)` answers the type-bound
`submit` move `DEPENDS`, though the recipient's PUT of the note to
`awaiting_approval` or to `approved` is refused (400), and the run of an
action policy's `only_if_may_act` rule on `enter: filling` in "acme", fired
by the note's create (a type-bound `__INITIALIZE__`), is sent to them. A
fix: answer a move under one
policy with each other policy's transition as the same body makes it (the
body that makes `submit` under Review makes `park` under Quick), or ask a
type-bound run's recipients without their flows.

<a id="moves-in-place-origin"></a>
## moves-in-place-origin: `in_place` takes the first flow as its origin, even when the content is in none of its states

Where no type-bound policy applies in any context of the content,
`may_act`'s `in_place` (`core/moves.py`, around line 401) takes the first
flow found as the policy whose in-place transition is known, and asks every
other flow as the body would decide (`_Possible.any_of`). When the content
is in none of the first flow's states, its in-place transition is none
(the edit allows nothing under it), while a flow the content is in has its
own in-place transition, read only as one of many: the answer is
"depends" where that flow's in-place grant decides it exactly, and it
changes with the order the writer's grants are read in. The test that
would expose it: two flows over `tests://Note`, "Other" (states reading a
`phase` field the note lacks) and "Review & approve"; a writer holding
Other's `["age"]` (read first) and Review's `["__SAME_STATE__"]` in "acme";
a note in "filling": `may_act_on(...).in_place` is `DEPENDS`, though a PUT
changing only another field is allowed (200), and `YES` with the two roles'
order swapped. A fix: take as origin the first flow (or type-bound policy)
the content is in a state of.

<a id="flow-role-write-tooling"></a>
## flow-role-write-tooling: role writes, and domain changes, are not checked against stranded instances

A role naming a flow (#70), and the assignment of such a role in a new
context, are scoped-rbac's writes: scrud neither refuses nor reports them
when they bring a flow into a context holding instances in no state of it
(spec §5, owner: "tooling later"). Nor does a PUT widening a flow's
`domain`, or a type added to a family a domain names: only an adoption runs
the stranded-instance check. Such instances' next writes through the flow's
grants are refused (the transition is invalid under the flow) until they
are fixed.

Test: a flow adopting a revision with states `a` and `b`; an instance in
"acme" in state `c`; assign a role naming the flow in "acme". Nothing
refuses or reports it, and a PUT of the instance through the role's grant
is a 403. A tool would list, for each flow, the instances in the contexts
it is used in that are in no state, or several, of its adopted revision
(the adoption's scan without the adoption), and could back a role write
check once scoped-rbac offers a hook (`role-policy-validator-hook`).

<a id="flow-plain-grant-tooling"></a>
## flow-plain-grant-tooling: nothing finds the plain grants that bypass a flow

A plain grant (no `scrud_workflow` condition) is restricted by no flow
(#70, owner decision 2): a role holding one on a type in a context where
another role names a flow moves content into any state, or none, and
records no flow transition. That is by design; finding such roles is later
work (spec, "Non-goals").

Test: a flow named by a role in "acme" on `tests://Note`, and another role
in "acme" with a plain `http.PUT` on `tests://Note`. Nothing reports the
second role. A tool (a system check, or a management command) would list
the roles whose plain write grants on a type overlap a context and type
where a flow is named.

<a id="role-policy-validator-hook"></a>
## role-policy-validator-hook: role writes cannot refuse a bad flow reference

scoped-rbac 0.14 validates a role definition only by its operators being
registered (`scoped_rbac/definitions.py`), with no hook for an operator's
configuration, and the role routes are scoped-rbac's. So a
`scrud_workflow` grant whose `policy` is malformed, names no policy, a
type-bound one, or one whose domain does not cover the grant's type, is
stored; `scrud_django.W023` reports it and the grant fails closed (#70,
spec §3). An upstream validator hook (scoped-rbac calling a registered
operator's configuration check on a role write) would let scrud refuse it
with a 400.

Test: POST a role whose `http.PUT` grant on `tests://Note` is a
`scrud_workflow` condition with `"policy": "urn:scrud:workflow:x:missing"`
to scoped-rbac's role route. It is stored (201) today; with the hook it
would be a 400.

<a id="flow-reference-refusal-reasons"></a>
## flow-reference-refusal-reasons: a refusal does not say why a grant's flow reference did not apply

Spec §3 (#70): a grant whose `policy` does not resolve, or names a policy
whose domain does not cover the type, allows nothing, "and the write's
refusal says why when the writer may read the role". The refusal's
`reasons` name the flows tried (`core.workflow.flows_tried_reasons`), which
are only the ones that resolved and cover the type: a reference that did
not is not named. `scrud_django.W023` reports such references to
administrators.

Test: a user whose role (which they may GET) has a `scrud_workflow` grant on
`tests://Note` naming `urn:scrud:workflow:x:missing`; their PUT of a note
is refused, and its `reasons` say nothing of the reference. A fix would add
a reason per unresolved reference of the requester's grants, when they may
read the role (`flows_tried_reasons`, from `requester_flows`' gathering).

<a id="flow-default-references"></a>
## flow-default-references: settings defaults naming a flow are neither checked nor counted by a delete

`scrud_django.W023` reports bad flow references in stored roles, and a
delete of a flow is refused while a stored role names it
(`core.policy_revisions`, `roles_naming`). A settings default
(`SCOPED_RBAC["POLICY_FOR_AUTHENTICATED"]`, `POLICY_FOR_STAFF`,
`POLICY_FOR_UNAUTHENTICATED`) naming a flow is code, and is neither: a bad
reference there fails closed silently, and the flow it names can be
deleted (#70, ruling T4-c).

Test: `POLICY_FOR_AUTHENTICATED` with a `scrud_workflow` grant naming
`urn:scrud:workflow:x:missing`: `manage.py check --database default` says
nothing. Name a stored flow there and DELETE the flow (with no revisions):
it is deleted (204). A fix: W023 over the defaults too, and the delete
refusal reading them (`contexts_using` already does).

<a id="flow-run-role-recheck"></a>
## flow-run-role-recheck: a flow's action run is sent whether or not a role still names the flow

An `ActionRun` from a flow (#70: its trigger names `workflow`) is judged at
send time under the flow's adopted revision then
(`outbox.resolution.states_in_context`, `flow_now`): gone, adopting
nothing, or no longer covering the type, it is skipped as `"no workflow"`.
It is not asked whether a role assigned in the run's context still names
the flow, so a run recorded before the role was removed is still sent
(each recipient still decided by their own GET and, with
`only_if_may_act`, their own moves).

Test: a flow named by a role in "acme"; a write recording a state rule's
run under it; delete the role's assignment; `send_actions()` sends the run.
A fix, if wanted: skip as `"no workflow"` when `contexts_using` of the
flow no longer reaches the run's context.

<a id="action-policy-domains"></a>
## action-policy-domains: one action policy for several types

An `ActionPolicy` names one `resource_type` in one context (#63). A
checklist app whose flows (#70) serve many types and organizations needs a
copy per type per context to notify on the same flow everywhere. A
follow-up may reuse the flow's design: a `domain` (type IRIs and family
prefixes) in place of `resource_type`, and a URN, with the policy applying
wherever a role names it, or a `policy` filter on a rule naming the flow it
fires for.

Test (of the wanted behaviour): an action policy with `"domain":
["https://checklists.example/types/"]` stored in "checklists" fires for a
write of any type in the family in any organization's context. Today it is
refused (400: `resource_type` is required).

<a id="workflow-urn-authority"></a>
## workflow-urn-authority: the URN authority rule is provisional

A workflow URN is `urn:scrud:workflow:<authority>:<name>`, and the
authority is chosen freely by whoever writes the policy (#70, owner:
provisional). Two apps choosing the same authority and name conflict when
installed together (409 at install), and nothing ties an authority to a
deployment or an organization. The owner may tighten it (a registered
authority per app, or a domain name), which would refuse URNs accepted
today.

Test (of a tightened rule): POST a policy with
`"urn": "urn:scrud:workflow:someone-else:simple"` from an app not owning
`someone-else`; it is accepted (201) today.

<a id="move-exits-requirements"></a>
## move-exits-requirements: a move's exits do not say what its transition requires

`may_act`, `may_act_on`, `actionable` and `my-work/mine/` answer from the
stored content and the user's grants, and evaluate no transition requirement
(#73), which reads the content the move would propose. So a form offering a
`submit` cannot show what the move needs until a write is refused for it. Each
exit could carry its transition's requirement messages (and names), under the
rule that shows the policy to the asker.

Test (of the wanted behaviour): a flow whose `submit` requires `complete` with
"Answer every required item before submitting."; `GET my-work/mine/` for an
assignee of an incomplete instance. The `submit` exit names no requirement
today; it should carry that message.

<a id="requirement-warning-repeats"></a>
## requirement-warning-repeats: one write can log an undecidable requirement's warning more than once

`WorkflowPolicy.unmet_requirements` (`scrud_django/workflow.py`) logs its
WARNING each time it is evaluated, and one write can evaluate a transition's
requirements several times: once for each grant naming the flow, and again
when a refusal asks the grants again with the findings in force: the
grants-only question of `core.workflow._findings_are_why` (asked when a
narrow check is given) and `refusal_reasons` (a refusal's `reasons`). The
narrow checks' own question no longer re-evaluates them
(`authz._not_finding_flows`). On DRF, `IsAuthorized`, the view's narrow
check, also asks the grants again inside `allowed_on`, with the findings in
force. The refusal is unaffected (`unmet` has one entry per flow); only the
log repeats.

Test: a flow whose `submit` requires `complete`, two roles of one writer each
with an `http.PUT` grant naming it, and a PUT submitting content without
`complete`, capturing `scrud_django.workflow` with `caplog`. There should be
one "cannot be decided" record; count them.

<a id="state-unknown-functions"></a>
## state-unknown-functions: a state condition calling an unknown function is accepted

A workflow state condition is compiled without type checking
(`WorkflowPolicy.compile_expression`, `scrud_django/workflow.py`), so one
calling a function the workflow's CEL environment lacks (`changed(s)`, or a
misspelled `x.startswith('a')`) compiles, fails to evaluate on every content
and is no match: no content is ever in that state. `W005` and `W022` report
undeclared properties, not functions. A transition's requirements are
refused for this when the policy is written (`unknown_functions`, #73);
states were left as they are, as refusing them now could refuse a stored
policy that loads today (`scrud_django.E005`).

Test: POST a legacy `WorkflowPolicy` whose state `"open"` is
`changed(step)`. It is stored (201) today; it should be refused (400
`workflow-policy-invalid`) naming `changed`, or at least warned of by a
system check.

# Decided

<a id="action-run-per-flow-source"></a>
## action-run-per-flow-source: one rule records a run for each policy a transition was taken under

Decision (#70, ruling T7-b): a rule of an `ActionPolicy` records one
`ActionRun` per source of its trigger in a context: the type-bound policy's
transition, and each of the writer's flows' (`outbox.triggers`,
`ContextDecision.flows`). Each is a distinct transition the write made,
named by its trigger (`workflow`, `revision`), judged at send time under its
own policy. Merging them would be a design change. The cost: where a
type-bound policy and a flow (or two flows) both take a transition of one
name, or enter a state of one name, a rule keyed by it emails each
recipient once per source. The README says so ("Workflow flows shared
through roles"); `action-notification-digest` would collapse them.

`tests/test_action_flows.py::test_transition_rule_fires_from_flow` pins a run
from each policy beside a type-bound one.

<a id="core-allowed-methods-existence-leak"></a>
## core-allowed-methods-existence-leak: `core.allowed_methods` takes a loaded item

Decision: a front end given the key calls
`core.resources.allowed_methods_for`, which runs each method's request
check first and looks the item up only once one passed, then defers to
`allowed_methods` with it. A requester refused every method gets `Allow:
OPTIONS` for a missing, a hidden and an existing key alike, as on the DRF
route. The ninja type routes answer OPTIONS with their own operation over it
(`scrud_django.ninja.routers`, not scrudful's automatic OPTIONS), after
resolving the user as every other method does.

`tests/test_core_resources.py::test_allowed_methods_for_matches_the_drf_route`
pins it against the DRF route (an admin, a reader in "a", a user granted
nothing and the anonymous user; the list, a readable item, a hidden one, a
missing key and one that is no key), and
`::test_allowed_methods_for_looks_nothing_up_for_a_requester_refused_everything`
that nothing is looked up for such a requester;
`tests/test_front_end_parity.py::test_options_missing_and_existing_answer_alike`
and the `options-*` corpus cases compare both front ends.

<a id="core-options-copy-entry"></a>
## core-options-copy-entry: the ninja front end must refuse scrudful's OPTIONS copy at entry

Decision: every ninja operation passes `scrud_django.ninja.entry.entry`
first, which refuses a request rewritten from an OPTIONS
(`access.refuse_rewritten_options`: 403, 401 for the anonymous) before any
core function, as DRF's `initial()` does; scoped-rbac's URL wrapping refuses
it too. A real OPTIONS reaches only scrud's OPTIONS operations, whose
body-less copies the core builds itself (`_options_copy`).

`tests/test_ninja_api.py::test_rewritten_options_is_refused_before_the_core`
(a probe route) and `::test_rewritten_options_is_refused_on_the_real_detail_route`
(the ninja API's partner-profiles detail route, an existing item) send an
OPTIONS rewritten to a PUT by middleware and assert a 403 with no call of
`core.resources.check_request`, which the same PUT, not rewritten, reaches;
`::test_entry_itself_refuses_a_rewritten_options` asks `entry` past the URL
wrapping.

<a id="own-code-reads-stored-content"></a>
## own-code-reads-stored-content: operators and permission classes of your own get the content as stored

Decision: only CEL conditions read a resource as it is in the context they
are evaluated in (`scrud_django.permissions.condition_resource`); an
operator function, and a `has_context_permission` of your own (with its
`super()` call), get the content as stored, or in the workflow check the
body as sent, its `rbac_context` the whole value.

Such code may refuse by every context a resource is in (`"archived" in
rbac_contexts_of(obj)`): giving it the content with one context as its
`rbac_context` would turn that refusal into an allow
(`tests/test_condition_contexts.py::test_an_adopters_has_context_permission_reads_the_stored_content`
and `::test_an_operator_gets_the_stored_content`). So a negated condition
written in a `has_context_permission` of your own, or an operator, on
`rbac_context` reads the whole value, as before 0.13.0; an override reads
each context through its `super()` call by passing
`condition_resource(obj, context)`. Beside a `has_context_permission` of
your own, the scrud views ask the grants themselves, each context read as
the resource is there, on the detail route and in the post-save check, as
the list does (`ListValidatorsMixin.check_grants_in_each_context`), so a
negated CEL condition holds on such views too and the list and the detail
route agree
(`tests/test_condition_contexts.py::test_an_overriding_view_shows_on_its_detail_route_what_it_lists`).

<a id="custom-contexts-conditions"></a>
## custom-contexts-conditions: a context of your own leaves the object as it is

Decision: a condition evaluated in a context that a `contexts_for` of your
own names (an `IsAuthorized` subclass reading, say, a resource's `team`)
reads the object as stored, unless that context is also one of the
resource's `rbac_context` contexts.

`scrud_django.permissions.in_context` sets `rbac_context` to the context a
condition is evaluated in only when the resource is stored there: what
`rbac_context` should read in a context the resource is not stored in is
the view's to decide, not scrud-django's. For such a view, a condition on
`rbac_context` (`rbac_context != "x"`) reads a resource stored as
`["x"]` as the list, as it did before 0.13.0, and the list and the detail
route agree on it
(`tests/test_condition_contexts.py::test_a_view_reading_its_own_contexts_lists_what_its_detail_route_shows`
covers a team that is one of the resource's contexts). Write such
conditions on the fields the view's contexts come from instead.

<a id="policy-recheck-isolation"></a>
## policy-recheck-isolation: concurrency control assumes READ COMMITTED

Decision: READ COMMITTED is the supported isolation level; the
`scrud_django.W002` database check warns about any other.

A write blocked on a resource's row lock (a PUT or DELETE) or on the
`WorkflowPolicy` type lock reads, once it gets the lock, what the writer it
waited for committed: its precondition, its workflow check and the
`WorkflowPolicy` uniqueness re-check
(`ResourceViewMixin.serialized_policy_save`) see that write. That holds under
READ COMMITTED, PostgreSQL's default and Django's MySQL backend's default.

Above it, on PostgreSQL 14 (set with `OPTIONS["isolation_level"]`; probed
with two concurrent writes, the first paused holding its locks while the
second was sent):

- Two PUTs or DELETEs of one resource: at REPEATABLE READ and SERIALIZABLE
  the second fails with "could not serialize access due to concurrent
  update", a 500, instead of a 412 or 400.
- Two POSTs to a list with the same `If-Match`: at REPEATABLE READ both
  create (201), with no error. The transaction's snapshot is taken by its
  first statement, the type lock, before it waits, so the second evaluates
  the list without the first's resource
  (`tests/test_conditional_create.py::test_two_conditional_creates_with_one_etag_give_one_201_and_one_412`
  fails so). At SERIALIZABLE the second fails with "could not serialize
  access due to read/write dependencies among transactions", a 500, and
  creates nothing.
- Two `WorkflowPolicy` creates for one type and context: the same. At
  REPEATABLE READ both are stored (201), a duplicate, with no error: the
  uniqueness re-check (`ResourceViewMixin.serialized_policy_save`) reads a
  snapshot taken before the first committed. At SERIALIZABLE the second fails with the
  read/write dependencies error, a 500, and no duplicate is stored.

Reading the candidate policies with `SELECT ... FOR UPDATE` in the re-check
would not help at REPEATABLE READ: the second's snapshot does not hold the
first's policy, so there is no row to lock. On MySQL or MariaDB at REPEATABLE
READ (the server default, which Django's backend overrides unless
`OPTIONS["isolation_level"]` says otherwise), the re-check reads its
snapshot and can miss a concurrent duplicate (not tested here; nor is
SERIALIZABLE there). Duplicates fail closed (writes of the type in that
context are `ImproperlyConfigured`) and the `scrud_django.E002` database
check reports them.

`stored_policies_for` reads through the write database
(`router.db_for_write(Resource)`), so a read-replica router does not make the
re-check read stale rows
(`tests/test_policy_duplicates.py::test_policy_lookup_reads_the_write_database`).

<a id="list-last-modified-deletes"></a>
## list-last-modified-deletes: a removal moves `Last-Modified` only where it cannot leak

Decision: a list's `Last-Modified` moves when a resource leaves a context in
which the requester may list every resource; where they read only some (a
conditional grant), it does not, and the `ETag` is the validator to use. The
stamps are kept, never pruned.

A resource that is deleted, or saved with content no longer in a context,
stamps that context for its type (`scrud_django.models.ResourceRemoval`), and
`ResourceViewMixin.list_last_modified` takes the newest stamp of the contexts
the requester reads outright (every context for a superuser, every context
not plainly reserved for a grant in every context;
`scrud_django.filters.readable_removal`). A stamp in a context the requester
reads only by a condition could be of a resource the condition refused:
moving `Last-Modified` for it would tell them that a resource they may not
read left, the side channel the per-requester validators closed. So after a
conditionally readable resource is deleted, a client that revalidates with
`If-Modified-Since` alone can get 304; the list's `ETag` (the page's
resources, the count, the query parameters) changes, and `If-None-Match`
takes precedence (RFC 9110 §13.2.2).

The same holds, for the same reason, for a view whose `IsAuthorized`
overrides `contexts_for` (its contexts are not the stamped ones) or
`has_object_permission` or `has_context_permission` (it may have refused the
resource that left), and for `GenericViewMixin` lists (models of your own
have no stamps): a deletion changes their `ETag`, not their `Last-Modified`.
`tests/test_list_removals.py::test_a_removal_a_condition_decides_does_not_move_last_modified`
pins the conditional case.

Possible change, if wanted: store a removed resource's content with its stamp
so that the condition can be evaluated on it, at the cost of keeping deleted
content.

Stamps are not pruned (no command removes them): there is one row per type
and context a resource ever left, which grows with the number of contexts
in use, not with the number of removals. Removing a stamp could move a
list's `Last-Modified` back to before a removal and answer 304 for a list
that lost a resource; a stamp of a context nobody reads anymore costs one
small row.

<a id="public-type-metadata"></a>
## public-type-metadata: services, collection schemas and contexts are public

Decision: resource type metadata is public by design: clients need the
schemas and contexts to build requests, and types are global, not per
context.

`get_service_list`, `ResourceCollectionSchemaView` and
`ResourceCollectionContextView` (`scrud_django.views`) are `AllowAny`.
`services/` lists every registered type; `collections-json-schema/<slug>/`
embeds the type's whole JSON Schema; and both collection views answer 404
for an unknown slug and 200 for a known one. The README says so. Resources
themselves, the schema and context documents among them, stay RBAC-checked
on their own routes.

<a id="delete-no-workflow-check"></a>
## delete-no-workflow-check: DELETE is not checked against the workflow

Decision: a workflow policy governs updates; a DELETE is authorized by RBAC
alone.

`ResourceViewMixin.destroy` checks object and request RBAC but runs no
workflow check: a user who may `http.DELETE` a resource may delete it in any
state, whatever `restrict_update` says. If deletes must follow the workflow,
a delete transition would have to be added to the policy model and
authorized in `destroy`.

<a id="policy-grants-are-admin"></a>
## policy-grants-are-admin: CEL cost, ReDoS and JSONPath cost need an administrative grant to exploit

Decision: no cost limit; writing a `WorkflowPolicy`, a role's condition or a
type's JSON Schema is an administrative grant, and the release notes say to
treat it as one.

Workflow state conditions are CEL evaluated by `scoped_rbac.cel`; a condition
can be expensive (a regular expression with catastrophic backtracking, a large
comprehension), as can a JSONPath expression in a type's configuration. Only
someone with an administrative grant can write them, so this is not reachable
by ordinary writers. If untrusted users may hold those grants, CEL evaluation
would need a time or cost bound, and patterns that scoped-rbac or `re` cannot
run in bounded time would have to be refused.

<a id="policy-defaults-are-fallbacks"></a>
## policy-defaults-are-fallbacks: a stored workflow policy replaces the settings default

Decision: `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]` gives a type's
policy only in a context without a stored `WorkflowPolicy` for it; a stored
one replaces it there, and writing one is an administrative grant
([policy-grants-are-admin](#policy-grants-are-admin)).

`scrud_django.workflow.workflow_policies_for` takes a context's stored policy
for the type when there is one (`stored_policies_in`) and the settings
default (`default_workflow_policy_for`) only otherwise; the two are never
combined. A `WorkflowPolicy` write is authorized like any resource's, by
grants on the `WorkflowPolicy` type in the policy's `rbac_context`, and
`WorkflowValidator.validate_policy` checks only that the policy is valid
and the only one for its type there, not the writer's rights on the type it
governs. So whoever may POST (or PUT) a `WorkflowPolicy` in a context can,
with no rights on the governed type, replace the deployment's default for
any type there, loosening it, and rename or redefine transitions, which
changes what every `scrud_workflow` grant in that context allows (a grant's
`authorized_transitions` are names, looked up in whichever policy applies).
Deleting the stored policy restores the default. No deployment-wide workflow
invariant can be enforced through the defaults; the README ("Workflow
policies") says so.

A future "floor" mode could make the default binding: a setting under which
a stored policy may only restrict its type's default (for instance, every
transition it defines must be one the default defines between the same
states, under the same name), checked by `validate_policy` and by the
`scrud_django.E005` database check, or under which a write must pass both
policies. Another option is to require, for a `WorkflowPolicy` write, a
grant on the governed type as well. Neither is planned.

<a id="eager-callable-default-policies"></a>
## eager-callable-default-policies: a callable default that raises fails every type

Decision: kept as documented; give default policies as mappings, which are
checked per type.

`SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]` is checked per type
(`scrud_django.conf.DefaultWorkflowPolicies`, system check
`scrud_django.E001`), and one invalid default only affects its own type, when
the setting gives policy content (mappings) or `WorkflowPolicy` objects that
were built successfully. A dotted-path function that builds `WorkflowPolicy`
objects eagerly and raises on an invalid one cannot be isolated: the setting
cannot be loaded, E001 reports it, and every type's default fails. The 0.12.0
release notes and `DefaultWorkflowPolicies` recommend mappings, and
`tests/test_default_workflow_policies.py::test_a_callable_that_raises_is_one_error_for_the_setting`
pins the behaviour. A mapping of type URI to a function per policy, called
and checked per type, would isolate it.

<a id="schema-error-echoes-compiler-text"></a>
## schema-error-echoes-compiler-text: a refused JSON Schema's 400 echoes fastjsonschema's message

Decision: kept; the text is the writer's own schema, reported back to them.

A JSON Schema written through the API must compile
(`scrud_django.validators.compile_json_schema`); when it does not, the 400
`JsonSchemaInvalidError` detail is "The JSON Schema does not compile: " followed
by fastjsonschema's exception text, which quotes parts of the schema (a refused
`$ref` URI, an invalid keyword value). It reveals nothing the writer did not
send, and no fetched content is included (remote `$ref`s are refused before
any fetch). The text is fastjsonschema's and may change between its versions.
A stored schema that does not compile gives other writers a generic detail.

<a id="collection-context-terms"></a>
## collection-context-terms: the collection JSON-LD context keeps its `opententeams:` terms

Decision: kept as it is; the `api.openteams.com` IRIs and the JSON-LD built
on them are part of the API's semantics and of what clients and stored data
already use, so a library release does not change them.

`collections-json-ld/<slug>/` (`ResourceCollectionContextView`) defines the
prefix `openteams` but maps `first`, `previous`, `next` and `last` to
`opententeams:first` and so on, a prefix nothing defines; and its term
definitions are the document itself, not wrapped in `@context`. A JSON-LD
processor therefore does not expand those four terms to
`https://api.openteams.com/json-ld/...`, and one that expects a context
document must wrap the body in `{"@context": ...}` itself. 0.12.0 changes only
the media type it is served as (`application/ld+json`, as its `Link` says).
`first` and `last` are never sent in a list.

<a id="core-type-check-ci"></a>
## core-type-check-ci: mypy is not run in CI

`scrud_django/core/` type-checks clean (since the `TypeSpec` rework), but
nothing keeps it so: mypy is not a dependency and no CI job runs it.
Django ships no stubs here (django-stubs is not installed), so the check
ignores unresolved imports and does not follow into other packages.

Test: this command reports `Success: no issues found`, and a `lint`-stage
job should run it:

```bash
uv run --with mypy mypy scrud_django/core --ignore-missing-imports --follow-imports=silent
```

<a id="ninja-3a-rulings"></a>
## ninja-3a-rulings: R1 to R5 of the additive ninja front end (0.16.0)

Decided in `docs/superpowers/plans/2026-11-12-ninja-phase3a-front-end.md`
(the owner may overrule; each says its cost if wrong there):

- **R1. The list route is not `scrudful_list`.** `scrudful_list` 400s a bad
  `page` or `page_size`; scrud's paginator clamps `page_size` silently (below
  1 or not an integer gives 100, above 1000 gives 1000) and answers 404
  "Invalid page.". The ninja list is a described GET that pages with
  `core.lists` and validates with the core's list ETag, Last-Modified and
  precondition functions, giving DRF's answers. So the spec's list-envelope
  change (`first` and `last`, page 1's `previous` as `?page=1`) and the
  scrudful `list_etag_func(request, queryset, page)` proposal are dropped.
- **R2. Conditional create is evaluated by the core**, not by
  `scrudful_create(list_load=...)`: the ninja create holds
  `core.writes.conditional_create_lock` and evaluates
  `core.lists.evaluate_list_preconditions` as DRF's `create` does
  (`tests/test_ninja_api.py::test_conditional_create_holds_the_type_lock`).
- **R3. Not served on ninja in 0.16.0:** the UI types (`ui_resource_type_urls()`),
  the studio's computed types (`studio_computed_type_urls()`) and the
  `ui-css-files` and `ui-js-files` views. `api()` does not mount them; a later release
  moves them onto core hooks. Lifted in part C: `api()` serves the UI types
  (`ui.types.ui_type_specs()`) and the studio's computed types
  (`ui.studio.computed.studio_computed_type_specs()`) when their apps are
  installed (`api(ui_types=False)` opts out), through their core hooks, and
  `tests/test_front_end_parity.py` pins their exchanges against DRF's; the
  file views are the UI app's own routes, served whatever the API.
- **R4. OPTIONS is scrud's own operation**, not scrudful's automatic one with
  an `allowed=` hook (see `core-allowed-methods-existence-leak`).
- **R5. Links follow the serving API's namespace.** The ninja routes keep
  DRF's route names under the `NinjaAPI`'s `urls_namespace`, and
  `core.urls.absolute_reverse` reverses `<request namespace>:<name>` first when
  the request was resolved under a namespace. This is how `href`, `Location`,
  `Link`s and `services/` point at the ninja routes.

R6 (no system check for `NinjaAPI(auth=...)`: the factory refuses `auth=`) and
R7 (the slug registry waits for the release that makes ninja the default) are in the plan too.

<a id="ninja-options-and-collections"></a>
## ninja-options-and-collections: OPTIONS on type routes, and where the collection documents live

OPTIONS on a ninja type route answers DRF's 204 with `Allow` from
`core.resources.allowed_methods_for` (and the HTTP Schema Resource link), not
scrudful's automatic OPTIONS. The collection documents
(`collections-json-schema/`, `collections-json-ld/`) moved into
`scrud_django/core/collections.py` and both front ends serve them
(`tests/test_core_collections.py`, and the `options-*` cases of
`tests/test_front_end_parity.py`).

# Done

Follow-ups fixed since they were recorded, each with the commit that fixed
it.

<a id="conditional-only-detail-reads"></a>
## conditional-only-detail-reads: a reader whose only grant is conditional lists resources but gets 403 on their detail route

A user whose `http.GET` on a type is granted only under a condition (say
`rbac_context != "x"`, in `"*"`) sees the resources the condition allows in
the list, but every detail GET, HEAD and DELETE of the type is a 403 (a PUT
is not: its request check evaluates the condition on the body):
scoped-rbac's request check has no resource to evaluate the condition on,
the decision is undetermined, and it lets an undetermined request through
only where the view defers to its object checks
(`AccessControlledAPIView.defers_to_object_checks`), which scoped-rbac's
viewsets do for `list` alone. It fails closed, and it predates 0.13.0. It
contradicts the README's "a list shows what the detail route shows". Found
in the review of scrud-django#2; scrud-django#3.

Fix: have the scrud viewsets defer `retrieve` (and the writes' object
checks) to their object checks too, once it is shown that nothing produces a
response before those checks run (validators, a 304 or 412, headers from the
object), as `defers_to_object_checks` requires. Test: a reader granted `http.GET` on JSON-LD in `"*"` under
`rbac_context != "x"` (and the list type outright) GETs a resource stored
in `"y"`: expect 200 (and 404 for one in `"x"`); get 403 today.

Fixed in 604d999 ("feat: an item route's request check defers an
undetermined condition to its object, workflow and post-save checks"), with
the owed-object-check guard of #60's fix round 1: an item route's request
check (GET, HEAD, PUT, PATCH, DELETE) passes an undetermined decision where
its object check follows, on DRF (`drf.permissions.ItemRequestDefers`,
which the scrud viewsets serve) and in the core's item routes
(`core.requirements.checking_item_request`). Test:
`tests/test_item_write_request_check.py`
`::test_a_conditional_only_reader_reads_the_detail_route`.

<a id="parallel-runs-share-whoosh-index"></a>
## parallel-runs-share-whoosh-index: two test runs in one checkout contend for the Whoosh index

Fixed in 3985c37 ("test: index nothing in the test run; the adapter's tests
connect its processor"), #71: the test settings configure no signal processor
and use haystack's `SimpleEngine`, so no test writes an index on disk; the
adapter's tests connect `OnCommitSignalProcessor` themselves
(`tests/conftest.py`'s `indexed`). The interim fix (each test process given an
index of its own, `WHOOSH_INDEX`, a `tempfile.mkdtemp()` removed at exit) and
`tests/test_search_index_isolation.py` went with #71.

The problem, kept for the history: `tests/settings.py` put the search index at
`tests/whoosh_index`, one directory per checkout, which every pytest process
run from that checkout wrote (`scrud_django.search.OnCommitSignalProcessor`
updated or removed a resource's document when its write committed). Two runs
at once (a forward and a `--reverse` run, or two sessions) contended for
Whoosh's write lock, and the one that lost logged an ERROR on the `haystack`
logger (for a removal, `Failed to remove document
'scrud_django.resource.<pk>' from Whoosh`, `whoosh.index.LockError`). A test
that asserts no ERROR was logged then failed: `tests/test_post_commit.py`
`::test_a_queryset_delete_logs_no_error_when_it_signals_every_deletion`. Runs
one at a time were not affected. This predated versions. Reproduction: three
loops in one checkout, at once, each running
`tests/test_conditional_create.py tests/test_delete_locking.py
tests/test_ninja_uniform_off.py tests/test_policy_cache.py
tests/test_policy_duplicates.py tests/test_post_commit.py` eight times: that
test failed in 4 of the 24 runs, its captured log holding only the `haystack`
LockError records, while eight such runs one after another all passed; the
same at the develop base, before versions, failed it in 1 of 24, with the same
records. The fix considered: give each test process an index of its own
(`PATH` under a `tempfile.mkdtemp()` removed at exit, or one named for the
process), so that concurrent runs share nothing on disk; or have that test
ignore the `haystack` logger's records, which say nothing of the delete it
checks.

The contention also hung the database suites run in containers sharing one
checkout: the child pytest of `tests/test_core_urls.py`
`::test_a_registry_of_its_own_loses_no_api_for_later_tests` waited forever in
haystack's `AsyncWriter` (it retries a held lock with no timeout). haystack's
`"STORAGE": "ram"` was not enough: Whoosh stages a RAM index's writes in one
fixed directory (`MAIN.tmp`) under the system's temporary directory, which
every process shares.

<a id="ui-ninja-routes"></a>
## ui-ninja-routes: the UI does not serve ninja-routed types

The UI app decides whether it serves a type by the views its API routes
resolve to (`scrud_django.ui.pages.route_views`), which it finds by
reversing `<slug>-list` and `<slug>-detail` outside any URL namespace, as
DRF's registration names them. scrud's ninja `api()` marks the views it
builds as the core's (`core.types.mark_route`), but names its routes in its
`urls_namespace` (`"scrud"` by default), so in a ninja-only project the UI
finds no route for any type: every page is the 404 of a slug it does not
serve, and every embed of one is refused. The system check
`scrud_django_ui.W004` names each such type (it said nothing before), and
the README and `docs/ui.md` say so. The test that would expose it: with
`tests.ninja_ui_urls` (the test types' ninja API under `/api/`, the UI at
`/`), `pages.served("partner-profiles")` should be the type, and a signed-in
GET of `/partner-profiles/` should answer the list's page (it answers 404;
`tests/test_ui_routes.py::test_a_type_routed_only_in_a_namespace_is_named`
pins today's behaviour). A fix (phase 3C) finds a type's routes under the
namespaces of the ninja APIs the project serves too, and maps API hrefs to
the UI from them (`selection.in_mount`, `embed._resolve`).

Fixed in 835331b ("feat(ui): the UI serves types routed by either front
end"): `scrud_django.core.urls` keeps a registry both front ends fill
(`note_api_routes(slugs, namespace=)`: DRF's registration with `None`,
`api()` with its `urls_namespace`), and `api_route_name` / `api_reverse`
find a type's route by its bare name, then in each noted namespace, as the
current URLconf reverses it; `absolute_reverse` falls back to those
namespaces too. The UI's route lookup (`pages.route_views`), embeds
(`embed.api_url`, `_resolve`), the API base (`selection.api_base`), the
studio's reverses and `scrud_django_ui.W004` use them. Pinned by
`tests/test_ui_on_ninja.py` (pages, writes, embeds, `in_mount`, the cookie
path, a published prefix and W003/W004 on `tests.mounted_urls` and
`tests.ninja_ui_urls` alike), `tests/test_core_urls.py` and
`tests/test_ui_routes.py::test_a_type_routed_only_in_a_namespace_is_served`.

<a id="ninja-semantic-urls-include"></a>
## ninja-semantic-urls-include: a ninja-only URLconf must include `scoped_rbac.semantic_urls`

The role routes (`roles/`, `role-assignments/`, `user-rbac-policy/`) add
semantic Links that scoped-rbac reverses by global name. A URLconf that
mounts only `scrud_django.ninja.api().urls` lacks them, and those three
routes answer 500 (`NoReverseMatch`). 0.16.0 documents the
`include("scoped_rbac.semantic_urls")` in the README; a system check, or
`api()` mounting them, belongs to the release that makes ninja the default
`scrud_django.urls`. Test: a URLconf of the ninja API alone; GET `roles/` as
a superuser; assert 200 (a 500 without the include).

Fixed in ad9d847 ("feat!: scrud_django.urls serves ninja"): the default
`scrud_django.urls` is the ninja API with `scoped_rbac.semantic_urls` at
`semantic/` (`tests/test_default_urls.py` follows the role list's Links
there). A URLconf of an app's own `api()` still includes it itself, as the
README says; one that does not is reported by scoped-rbac's own system
check, `scoped_rbac.E002` (`scoped_rbac.semantic_urls is not in the
URLconf`), whenever a front end serves a scoped-rbac resource, which every
scrud `api()` does. Pinned by
`tests/test_default_urls.py::test_an_own_api_without_the_semantic_urls_is_an_error`
(`tests.no_semantic_urls`: `roles/` raises `NoReverseMatch`, and the
checks report `scoped_rbac.E002`) and
`::test_the_default_urls_include_the_semantic_urls`.

<a id="core-write-orchestration"></a>
## core-write-orchestration: three front ends each orchestrated a write

Fixed in the commit "refactor(core): one write orchestration and one
DRF-identical JSON writer". A write's steps, in the DRF route's order, are
written once, in `scrud_django/core/writes.py`: `check_write_request` (the
body check of a POST or PUT, then the route's request check with the body),
`create_answer` (unless `request_checked`, those checks; then under the
conditional-create lock when the list's preconditions need its validators,
the preconditions, `create`, `answered_content`, the validators and the
`Location`), `item_write_answer` (unless `request_checked`, those checks;
the item looked up for the method with its row locked, given to an optional
`loaded`, its preconditions, then `write_item`) and `write_item` (the
`update` or `destroy` of an item already looked up, its preconditions
passed, and its answer). Each answers a `WriteAnswer` (status, content,
validators, `Location`, the written resource, or a failed precondition's
`problem`) that the front end only renders. The UI pages ask
`check_write_request`, then their prefix and header checks (`_entered`),
then `create_answer` or `item_write_answer` with `request_checked=True`
(the update keeping the item `loaded` for a refused PUT's form); the
studio's `answers._write` calls `create_answer` and `item_write_answer`;
ninja's `create` calls `create_answer` and its item writes `write_item`
(scrudful's item decorator looked the item up and evaluated its
preconditions). The DRF viewsets keep their own path. Pinned by
`tests/test_core_writes.py::test_create_answer_*` and
`::test_item_write_answer_*` (each answer, refusals and failed
preconditions included, against the DRF route's), with
`tests/test_front_end_parity.py`, `tests/test_ui_app.py`,
`tests/test_studio_writes.py` and the `front_end` suites unchanged.

<a id="core-json-response"></a>
## core-json-response: DRF-identical JSON bytes were written in two places

Fixed in the commit "refactor(core): one write orchestration and one
DRF-identical JSON writer". `scrud_django/core/json.py` (Django only) writes
JSON as DRF's `JSONRenderer` does (`drf_json_text`, `dumps_like_drf`,
`json_response`): compact or DRF-indented separators, UTF-8, U+2028 and
U+2029 escaped, NaN and the infinities refused. The studio's answers (its
`answers.json_response` is the core's), the UI's file views (which no
longer import the studio) and the ninja front end's indented JSON
(`negotiation.IndentingJSONRenderer`) write through it. Pinned by
`tests/test_core_json.py` (byte equality with `JSONRenderer`, compact and
indented).

<a id="studio-computed-to-compute"></a>
## studio-computed-to-compute: the studio's computed types still registered a viewset class

Fixed in 6224a24. `studio_computed_type_urls` registered each studio
computed type with `viewset_class=`, so a non-DRF front end got no content
for them, and the facade's `served_methods` listed PUT and DELETE for them.
Each now registers a `compute=` function (reading `request.GET`), served on
DRF by `ComputedResourceViewSet` with the same URLs and route names, and by
`scrud_django.core.computed.computed_answer` for any front end. Pinned by
`tests/test_studio_computed.py::test_studio_computed_types_register_their_compute`,
`::test_studio_computed_types_answer_through_the_core` and
`tests/test_core_parity.py::test_studio_computed_allow_parity`.

<a id="services-unrouted-types"></a>
## services-unrouted-types: `services/` failed when the serving URLconf did not route every registered type

Fixed in 5b9439f. The catalog is process-global: an entry no route of the
serving URLconf named (two APIs with different `types=` in one process, a
ninja-only URLconf after the DRF routes registered other types, the UI types
on a ninja API) raised `NoReverseMatch`, a 500, on either front end. The
catalog now leaves such an entry out (owner's call: a missing service is not
a server error). Pinned by
`tests/test_ninja_routers.py::test_a_ninja_only_apis_catalog_leaves_out_a_type_it_does_not_route`
and `tests/test_type_registration.py::test_the_catalog_leaves_out_a_service_no_route_names`.

<a id="ninja-uniform-errors-per-front-end"></a>
## ninja-uniform-errors-per-front-end: an API built with uniform errors off keeps scoped-rbac's errors native

Fixed in bffa697 and the fix round after it. scoped-rbac reads
`SCOPED_RBAC["UNIFORM_ERRORS"]` once, when the API is built:
`install_error_handlers` then registered only its native access-error
handler, so ninja's own handlers answered the rest with bodies of their own,
not DRF's (an anonymous GET of an item was a 401 `{"detail":"Unauthorized"}`,
a PATCH of a computed route a 405 `{"detail":"Method not allowed"}`, a
`compute`'s bare `Http404` a 404 `{"detail":"Not Found"}`), and its role
routers (`scoped_rbac_router()`) answered scrudful's 400, 412 and 428
natively, even with uniform errors turned on for the request. `api()` now
builds both as with uniform errors on (`errors.building_with_uniform_errors_on`,
a shim over scoped-rbac's cached settings, see `ninja-private-upstream-use`),
and `errors.answer_natively_when_off` answers each error as uniform errors
are for the request.

What is proven, by `tests/test_ninja_uniform_off.py` against an API built
with uniform errors off (`tests/ninja_off_urls.py`), byte for byte with
uniform errors off and on for the request: the uniform-errors corpus
(`UNIFORM_CASES`), the computed routes' cases, a `compute`'s refusals
(empty, list and dict messages included), the role routes' reads and their
errors (412 for a stale `If-Match` on PUT, PATCH, DELETE and POST, 428
without one, 400 for a malformed `If-Match` and a body that is not JSON,
404, 401) and `user-rbac-policy/`'s 405. Not a role body failing validation
with uniform errors off, which differs for any API
(`ninja-role-validation-native`).

<a id="ninja-postgres-subprocess-test"></a>
## ninja-postgres-subprocess-test: the first-parity-call test gives its subprocess a database of its own

The subprocess pytest of
`tests/test_front_end_parity.py::test_hooked_types_are_served_alike_on_a_processs_first_parity_call`
used to create `test_scrud` while the parent session held it. Fixed in bccf2e8: on PostgreSQL and MySQL it sets
`SCRUD_TEST_<ENGINE>_NAME` to `<name>_first_parity_call`.

<a id="ninja-accept-parameters"></a>
## ninja-accept-parameters: `Accept` media type parameters (`indent=N`)

Ninja's negotiation ignored the parameters of the accepted media type, so
`Accept: application/json; indent=4` came back compact on ninja and indented
on DRF. Fixed in 0157baa: negotiation keeps the parameters and rendering
passes `indent` through as DRF's `JSONRenderer.get_indent` does; parity
cases cover an item, a list, `services/` and the collection documents.

<a id="scoped-rbac-ninja-policy-vary"></a>
## scoped-rbac-ninja-policy-vary: `user-rbac-policy/` OPTIONS now sends `Vary: Cookie` through scrud's `api()`

Both front ends answer `Vary: Cookie` (68022e6): `authenticate_first`
resolves the user, which touches the session, on the `scoped-rbac-*` routes.
scoped-rbac's ninja router alone sends none. Pinned by
`tests/test_front_end_parity.py::test_role_routes_vary_alike`.

<a id="own-model-governance-edges"></a>
## own-model-governance-edges: three saves a governed model's receivers misjudge

`core.transitions.govern` connects `pre_save` and `post_save` receivers for the
model class itself, which leaves three edges:

* A multi-table-inheritance child of a governed model is not governed: the
  `pre_save` sender is the child class, which has no receiver, so its saves
  are never logged as skipping the check. Test: govern a parent, save a child
  instance outside `checked_save`; a WARNING on `scrud_django.workflow` is
  expected and none is logged.
* A save with `update_fields` is judged on the whole instance, not on the
  fields it writes: a transition (or an invalid state) in a field the save
  does not write is still logged. Test: load a governed instance, set its
  `state` in memory to a value the policy refuses, save with
  `update_fields=["title"]`; the row's state is unchanged, yet a WARNING is
  logged for the unsaved state.
* A thread started inside `checked_save` starts with an empty context
  (`contextvars`), so its saves of the model warn although the toolkit checked
  them. Test: inside `checked_save(Model)`, start a `threading.Thread` that
  saves an instance; its save logs a WARNING.

<a id="own-model-load-to-lock-race"></a>
<a id="own-model-router-checks-before-transaction"></a>
## own-model-load-to-lock-race: an own-model route checks the row as loaded, not as locked

(Merged with `own-model-router-checks-before-transaction`, which described
the same race.) An own-model router built from scoped-rbac's blocks
(`tests/own_models.py`, scoped-rbac's `crud_router` shape) authorizes the
row with `rbac_load` (and `item_check`) before `ModelWorkflow.save_checked`
or `delete_checked` opens its transaction, on the row as it loaded it. Those
two made no object check of their own: `save_checked` locks the row
(`select_for_update`) and runs the workflow check on it as stored, and
scoped-rbac's post-save check covers the contexts after the save only. A
concurrent write that moves the row (its `rbac_context`, or the parent a
custom `contexts_for` reads) to a context the user may not write, between
the route's load and the lock, was not seen by the object check: a DELETE
deleted the row there (204), and a PUT that writes the old context back
reached the workflow check, which answered a workflow error (400) where
the route answers 403 (404 for a row the user may not read).
`ModelWorkflow.write` and `.delete` already closed it for hand-written
routes, by making the object check on the row read again under the lock.

Fixed in the commit "feat(workflow): save_checked/delete_checked take
check_stored=; own-model routes check the locked row": `save_checked` and
`delete_checked` take a keyword-only `check_stored` (a callable taking the
stored row, raising to refuse), run on the row as read again and locked
(a fresh instance, not the route's), in the write's transaction, before the
workflow check (for an update; a create has no stored row) or the delete,
as `write` and `delete` run their own. `tests/own_models.py`, the README's
router and the demo's (`demo/articles/api.py`) pass their update's and
delete's `rbac_load` object check as `check_stored=` (`stored_check`: a row
in a reserved context is missing, else `access.check_object_access` in its
contexts, inside `covering`). Tests in `tests/test_ninja_own_models.py`:
`test_a_put_to_a_row_moved_after_its_load_is_refused` and
`test_a_delete_of_a_row_moved_after_its_load_is_refused` (the row moved
to "b" after the route's load and before the transaction; refused 403, or
404 for a user who may not read in "b", the row left in "b", nothing sent),
and `test_check_stored_runs_on_the_locked_row_before_the_write`.

What remains: `check_stored` is opt-in, so a router that calls
`save_checked` or `delete_checked` without it still acts on a row moved
after its load. Making the check the default (repeating the request
method's object check on the locked row inside `save_checked` and
`delete_checked`) would change behaviour for a route whose own `before`
check differs, and is not done. The routes still have no `entry`
decorator (see `ninja-entry-write-db`).

<a id="context-limits-test-alone"></a>
## context-limits-test-alone: a test that fails when run by itself

`uv run pytest -q tests/test_context_limits.py::test_a_context_over_2048_bytes_is_400`
fails on its own (`assert 49 == 37`, the `Resource` count after the request
against the count before it), on the base branch too, and passes in a full
run. The test counts `Resource` rows before its first `reverse(...)`, which is
what imports the URLconf and registers the types (12 rows); nothing earlier in
a lone run has done that. Fix: take `before` after the `reverse`, or register
the types in a fixture. Not fixed here.

<a id="ui-json-vary-accept"></a>
## ui-json-vary-accept: JSON from UI-enabled resource views does not send `Vary: Accept`

Fixed in the commit "feat!: /api/ serves JSON only", by removing the cause: the API no longer has an HTML
representation of the scrud UI at its URLs (the UI's pages are the UI app's, at
URLs of their own), so a JSON response of the API never shares a URL with
scrud UI HTML and no cache can serve one for the other. DRF's JSON responses
keep the `Vary: Accept` DRF's content negotiation sets (its browsable API is
still among its renderers). Pinned by
`tests/test_ui_negotiation.py::test_json_from_the_api_has_no_ui_vary`.

<a id="hooks-loaded-root-urlconf"></a>
## hooks-loaded-root-urlconf: `ensure_hooks_loaded` imports only `ROOT_URLCONF`

`scrud_django.core.types.ensure_hooks_loaded` imports `settings.ROOT_URLCONF`
once per process, so that a process that never served a request has the hooks
(and the `ui_authorization` declarations) its URLconf registers. A project
that sets a per-request URLconf (`request.urlconf`, from a middleware) whose
module registers types the root URLconf does not is served by that module's
registrations only once it has been imported (by its first request there).
Until then `requirement_for` and the UI's `pages.refusal` read the options
as registered so far: for the UI that fails closed (a custom viewset's type
is refused, not served, until its `ui_authorization` is registered), but a
type's `checks` and `object_checks` would be missing from a requirement asked
before. The test that would expose it: a process that imports only a
per-request URLconf's module lazily, asked `requirement_for` of one of its
hooked types before any request routed there. Not fixed here: scrud's apps
route through `ROOT_URLCONF`.

<a id="ui-api-base-cache"></a>
## ui-api-base-cache: `api_base` repeats its failed reverses for each href on an API not routing the UI's types

`scrud_django.ui.branches.selection.api_base` asks `api_route_name` for the
UI components' list first, then for each noted slug's list in turn
(`core.urls.api_slugs`) until one reverses. On an API that does not route
the UI's types (a ninja `api(ui_types=False)`; DRF and a default `api()`
route them), every call fails the UI components' reverses (the bare name,
then each noted namespace's) before it finds another type's list, and
`api_base` is called for each href a page maps (`Mount.href`, `in_mount`,
`cookie_path`, the middleware's `find_mount`): a page of many frames repeats
the same failed reverses many times. The answer depends only on the URLconf
serving the request, so a memo per URLconf (keyed by `get_urlconf()`,
cleared on `setting_changed` for `ROOT_URLCONF` as Django's own URL caches
are) would answer each later call at once. The test that would expose it:
on `tests/ninja_no_ui_types_urls.py`, count the `reverse` calls (or patch
`api_route_name`) over two `api_base()` calls, asserting the second makes
none.

<a id="core-unserved-order"></a>
## core-unserved-order: the core facade refuses an unserved method after the request check; both API front ends answer 405 first

A type whose `TypeOptions.methods` leave a method out (a UI branch
version's: GET, HEAD and OPTIONS) is refused that method by the core
(`core.writes.refuse_unserved`, 405) only after the request check:
`core.resources.load_for_read` and `core.writes.check_write_request` (so
`create`, `update`, `create_answer`, `item_write_answer`, `write_item`) and
`core.lists.readable_queryset` (a list's GET and HEAD) ask `check_request`
first, so the anonymous get 401 and a requester without the grant 403. For
a code type both API front ends answer it 405 first, for anyone: DRF's view
because scoped-rbac's request check leaves a method the view does not serve
(`http_method_names`) to its 405, the ninja routes because `type_router`
routes no operation for it (scrudful's 405, after authentication). Both
family routers (they serve the method, as the type's `methods` are data of
the request) answer after the request check, as the core does. The UI's
pages refuse a write first too (`pages._allowed`); a list page's GET asks
the request check first (since #59: then a requester who may create but not
list gets the page withheld, 200 with no rows, anyone else the request
check's refusal, or 405 for a type that serves GET to nobody). Who still meets the core's
order: a direct caller of the facade, the studio's writes
(`scrud_django/ui/studio/answers.py`: `load_for_read`, `create_answer`,
`item_write_answer`, which only write types the studio serves) and the
`tests/test_core_*` modules
(`test_core_ui_types.py::test_core_create_of_a_version_asks_the_request_check_first`
pins the current order). The test that would pin alignment: that test
inverted, `core_create`, `core_update` and `core_destroy` of a version by
the anonymous and by a user without roles each raising
`MethodNotAllowedError`, and `load_for_read(method="PUT")` likewise, before
any `access.AccessDenied`.


<a id="superuser-is-active"></a>
## superuser-is-active: scoped-rbac allows an inactive superuser everything; the workflow does not let one override

The workflow override (#31) is for active superusers only
(`scrud_django.core.authz.is_workflow_superuser`: `is_active` and
`is_superuser`), but scoped-rbac decides superusers by `is_superuser` alone
(`scoped_rbac.access`: `_build_policy_for` answers `ALLOWED`, and
`may_act_on` lets a superuser act on an object in no context, without
reading `is_active`). Django's `ModelBackend`, its login and DRF's
`SessionAuthentication` refuse an inactive user, and the ninja front end
cannot see one: scoped-rbac's `resolve_user`
(`scoped_rbac/ninja/blocks.py`), which every ninja route calls, makes an
inactive user anonymous whether it came from a `SCOPED_RBAC["NINJA_USER"]`
hook, a router's own `auth=` or the session. The divergence shows only where
the plain `request.user` is read: the htmx UI's pages and the studio
(`scrud_django/ui/pages.py`, `scrud_django/ui/studio/views.py`), which take
Django's session user as it is (an inactive one under
`django.contrib.auth.backends.AllowAllUsersModelBackend`, or a custom
backend whose `get_user` returns inactive users); DRF, under
`APIClient.force_authenticate` in tests or a custom authentication class
that returns an inactive user; and server code that builds a request for
such a user. There every RBAC check allows them (any read, any write, in any
context), yet the workflow check refuses their write where the policy
refuses it, as for anyone who is not a superuser. scoped-rbac is upstream
and not edited here; the fix is either scoped-rbac requiring `is_active`
(then nothing changes here) or scrud dropping `is_active` from
`is_workflow_superuser` (an inactive superuser then overrides too). The test
that would show the divergence, on the UI pages (`tests/ui.py`'s
`UI_URLCONF`, `ui_url`): with `AUTHENTICATION_BACKENDS` set to
`AllowAllUsersModelBackend` (so Django's session middleware loads an
inactive user), `force_login` an inactive superuser (`is_active=False`,
`is_superuser=True`) holding no roles; a GET of a ToDo's UI page in a
context where they hold no role answers 200 (scoped-rbac allows), while an
htmx PUT of a ToDo stored in no state (`status="nonsense"`) to
`"not started"` answers 400 with the workflow error
(`workflow-transition-invalid`), where an active superuser's answers 200
with `__OVERRIDE__`. On DRF the same two requests (GET 200, PUT 400) show it
with `APIClient.force_authenticate` of that user; a ninja route answers
that user as anonymous (401 or 403) and shows nothing. Aligned, both
answers would follow one rule.


<a id="outbox-autocommit-saves"></a>
## outbox-autocommit-saves: a bare save in autocommit commits before its outbox event is stored

`scrud_django.outbox.receivers.store_event` writes its `OutboxEvent` when
`scrud_post_save` or `scrud_post_delete` is sent, in whatever transaction
is open on the write's database. Every scrud front end, `ResourceRegistration`
and `ModelWorkflow` write in a transaction, so their events commit with the
write. A bare `resource.save()` or `resource.delete()` in autocommit does
not: `ResourceMixin.save` sends `scrud_post_save` after `super().save()`
returns, and `save_base`'s own `atomic(savepoint=False)` has committed the
row by then (the delete likewise). If the event's insert then fails (a
database error, a constraint, a JSON document MariaDB refuses), the write
stays committed without its event, which the outbox exists to prevent.
Today the receiver's docstring tells server code to wrap such
a save or delete in `transaction.atomic(using=...)`. The fix would wrap
`ResourceMixin.save` and `delete` (and `ResourceQuerySet.delete`'s
signalled deletes) in `transaction.atomic(using=db)`, so that the write and
its `scrud_post_*` receivers commit or roll back together, in autocommit
too (a savepoint, no more, inside an open transaction). The test that would
expose the gap: a `TransactionTestCase` (so that autocommit is real) with
`SCRUD_OUTBOX={"TYPES": ["tests://ToDo"]}` that patches
`OutboxEvent.objects.create` to raise, calls a bare `resource.save()` of a
changed ToDo outside any atomic block, and asserts that the exception
propagates, that the row's new content persists, and that no `OutboxEvent`
exists; with the fix, the content would be the old one.

<a id="ninja-hsr-link-targets"></a>
## ninja-hsr-link-targets: an API included under an outer namespace cannot describe its links

scrudful builds a route's HTTP Schema Resource without a request (its link
functions are called with `(None, None)`), and the ninja routers reverse
those links within the API's own `urls_namespace` first
(`namespace=urls_namespace`, `core.urls.absolute_reverse`), so a ninja HSR
names the ninja routes when both front ends are mounted (pinned by
`tests/test_front_end_parity.py::test_each_front_ends_hsr_links_to_its_own_routes`).
An API included under an outer namespace
(`path("v1/", include(([path("api/", api.urls)], "v1")))`) is reversed as
`v1:<urls_namespace>:<name>`, which the describing code does not know: the
plain name is tried next, so the HSR names the DRF routes when they are
mounted, and fails without them (ninja's `ConfigError` from
`NoReverseMatch: 'json-schema-detail'`, a 500), though the item's own
`Link`s (reversed with the request) resolve. Test: that URLconf with a
ninja-only API; GET an item (200), then its HSR link; assert a 200 whose
links start with `/v1/api/`; it raises today.

Fixed in the commit "feat: links and HSR documents stay in the serving
version under any mount", for API versions (`api(label=...)`):
a version's describe-mode link closures (`ninja.routers._link_namespace`)
reverse within the version's full namespace (`ApiContext.full_namespace`,
found from the URLconf when a link is built, outer namespaces included),
and `core.urls.absolute_reverse` maps a version's short namespace to its
full one (`core.urls.versioned_namespace`), so a version's HTTP Schema
Resources name its own routes under any mount and never another version's
or a global route. An unversioned `api()` nested under outer namespaces
is described there too, by the commit "fix(ninja): an unversioned API
under an outer namespace describes its HSR links there": its closures
reverse within `core.urls.full_namespace` of its `urls_namespace` (the
short name, as before, for an API routed at the top level, not yet
routed, or routed in several namespaces), and `absolute_reverse` treats a
qualified `namespace=` whose last segment is a noted API's as that API's,
so a name it lacks raises rather than falling back into another API. A
flat unversioned API is described exactly as before. A version included
twice in one namespace is `scrud_django.E010` (naming the version); under
two namespaces, `scrud_django.E014`. Pinned by
`tests/test_versioned_links.py::test_hsr_documents_stay_in_the_version`
(v1 at `/v1/`, v2 at `/x/v2/` under the outer namespace `x`: every link
target of each list's and item's HTTP Schema Resource is the version's and
answers 200, the stored type under v2's slug `todo-items` included),
`::test_an_unversioned_api_under_outer_namespaces_describes_its_links_there`
(`tests.nested_api_urls`: an unversioned API at `a:b:inner`, `/a/b/api/`)
and `::test_a_versioned_namespace_included_twice_is_e010_not_e014`.

<a id="ninja-namespace-fallback-logging"></a>
## ninja-namespace-fallback-logging: a link that falls back across namespaces is silent

`core.urls.absolute_reverse` reverses `<request namespace>:<name>` first and,
failing that, the bare name; the docstrings document it. When both front
ends are mounted, a ninja answer (a `Link`, `Location`, a service catalog
entry, a workflow error's `policy`) can then point at the DRF mount, with
nothing logged, and the parity harness would not catch it because both
mounts route everything. `StoredPolicyReference.url` also returns `None`
when neither reverses (pre-existing). Fix: log at debug (or warn) on the
fallback when a namespace was present, or make the fallback opt-in for the
ninja adapter. Test: reverse a name the namespace lacks and assert the log
record.

Fixed in the commit "feat: links and HSR documents stay in the serving
version under any mount": within an API version, `core.urls.absolute_reverse`
and `first_absolute_reverse` reverse within the version's full namespace
only, with no fallback to the bare name or another API's namespace; a
failure is logged at ERROR on `scrud_django.urls` (naming the version and
the route) and raises `NoReverseMatch`. Outside versions the order is
unchanged, and falling back from the namespace to the bare name is logged
at DEBUG on `scrud_django.urls` (the fallback to the noted namespaces,
taken only for a request no API serves, such as a UI page's, is not).
`StoredPolicyReference.url` goes through `absolute_reverse`, so a workflow
error's `policy` stays in the version (it still answers `None` when nothing
reverses). Pinned by `tests/test_versioned_links.py`:
`::test_a_route_missing_from_a_version_is_an_error_not_a_neighbour`,
`::test_a_version_never_falls_back_to_a_bare_name` (a global route of the
same name beside the versions), `::test_an_unversioned_bare_name_fallback_is_logged_at_debug`
and `::test_a_refused_transitions_policy_url_stays_in_the_version`.
The statically reversible case is a system check: `scrud_django.E019`
reports a routed version whose types' routes (`<slug>-list`,
`<slug>-detail`) do not reverse within its full namespace as scrud
reverses its links (a list with no arguments, an item with its key alone),
as under a prefix that captures a path parameter
(`tests/test_versioned_api.py::test_a_version_whose_type_routes_do_not_reverse_is_an_error`).
An own-model router's route names are the app's and are not reversed.

<a id="versioned-kind-mismatch-with-unversioned"></a>
## versioned-kind-mismatch-with-unversioned: one IRI registered unversioned as computed and by a version as stored is not checked

`core.types.register_type_options` refuses a version whose hooks for a
stored type differ from an unversioned registration of the same IRI, in
either order (`ImproperlyConfigured`), and `scrud_django.E016` refuses a
stored type served as a computed type by another version. Neither looks
at an IRI registered **unversioned as a computed type** (`TypeOptions`
with a `compute`) and **by a version as a stored type**, or the reverse:
the cross rule is skipped whenever either registration is computed, and
E016 compares versions only. The two then share one `ResourceType` row
(stored documents and slug), and outside a version `type_options` answers
the computed registration while the version serves stored rows of that
type. Fix: in `register_type_options`, refuse an IRI whose unversioned
and versioned registrations differ in kind (computed against stored),
in either order, as E016 does between versions. The test first written
here called `register_type_options` directly (`TypeOptions(compute=fn)`
unversioned, then `TypeOptions()` for `label="k1"`, and the reverse); that
direct call still raises nothing (`core.types._register_versioned`
compares two stored registrations only), since the fix below landed in
the claims a type spec makes, not in `register_type_options`: its tests
are the spec-path ones listed below, and the direct call is recorded in
`versioned-options-direct-register`, which is open.

The consequence was understated: the case was not checked whichever the
registrants, not only an unversioned and a versioned one. A computed
spec under a stored type's IRI recorded no claim and was compared with
nothing, yet wrote the one row (its schema and context, and
`uses_reversion=False`): the stored type's valid bodies got 400, bodies of
the computed schema were accepted, and its revision history stopped; two
unversioned `api()`s under one slug also replaced the stored type's hooks
with the computed type's `compute`; DRF's `computed_resource_type(...,
viewset_class=...)` did the same; and E016 compares versions only.

Fixed in the commit "fix: one type IRI is stored or computed, not both":
every json or computed spec that is not a built-in type's, and DRF's
`computed_resource_type` with `viewset_class` (which has no spec), claims
its IRI with its kind (`registration._claiming`), and a registration of
the other kind is `ImproperlyConfigured` naming the IRI, both
registrations and both kinds, whoever registers them (two unversioned
APIs, an unversioned API and a version, two versions), in either order,
before `api()` registers anything (`check_representations`). Two computed
registrations of one IRI by different labels, or unversioned, are not
compared (`versioned-computed-row-churn`); one label's are since the
commit "fix: a label declared again with a computed type's other
documents is refused" (`versioned-redeclared-documents`).
`register_type_options` keeps its own rules. A failed unversioned claim
now withdraws only itself (claims are counted per registrant). Tests in
`tests/test_versioned_registries.py`:
`::test_a_version_cannot_compute_an_unversioned_stored_type`,
`::test_an_unversioned_api_cannot_store_a_versions_computed_type`,
`::test_two_unversioned_apis_cannot_store_and_compute_one_type`,
`::test_two_versions_cannot_store_and_compute_one_type`,
`::test_a_drf_computed_viewset_cannot_compute_a_stored_type`,
`::test_computed_registrations_of_one_type_with_other_documents_still_build`
and `::test_a_failed_unversioned_claim_leaves_a_concurrent_one_standing`.

<a id="studio-catalog-under-version"></a>
## studio-catalog-under-version: the studio's type catalog ignores the version

Under a version binding the studio's type-catalog computed type
(`ui-type-catalog/all/`) still lists every registered type, while the type
browser and the pages show only the version's (`docs/ui.md` mentions it).
Test: in `tests/test_versioned_ui.py`, serve a version holding one of two
registered types and GET its `ui-type-catalog/all/`; it should list that type
only, and lists both today.

Fixed in the commits "fix(ui): the studio names a version's types by the
version's slugs" and "fix(ui): a version's studio lists only the types it
serves": `ui.studio.views.registered_types`, which the type browser, the type
pages and the catalog read, lists the types of the version it runs as
(`serving_label`: the version the UI binds to for the studio's views, the
version serving it for the catalog) that the version serves, by its built
API's types (`ninja.versions.built_versions`, never a slug only an
unversioned registration gives a type), each under its slug there. Served by
the version the UI binds to, the catalog also leaves out a type the UI
refuses (`answers.serves`), as the type browser does. The same change gave
the studio a type page, strip and browser entry for a type a version serves
under a slug of its own (v2's `todo-items` over the row's `todo-lists`), which
answered 404 and was not listed. Tests: `tests/test_versioned_ui.py`
`::test_the_type_catalog_lists_the_serving_versions_types`,
`::test_a_versions_type_catalog_leaves_out_an_unversioned_apis_type`,
`::test_the_ui_versions_catalog_leaves_out_a_type_the_ui_refuses` and
`::test_a_bound_studio_serves_and_lists_a_type_under_its_versions_slug`.

<a id="own-model-stored-in-object-check"></a>
## own-model-stored-in-object-check: an own-model route's object check never reads `stored`

Own-model routes on scoped-rbac's blocks never get `stored` in their object
check, so a plain `stored` condition cannot pass there, and an own-model GET
condition on `stored` reads nothing (`_content()` is `None` for a model
instance; see the `readable` lambda of `ModelWorkflow`). Test: grant
`http.GET` on an own model with `stored.title == "t"` over a row titled
`t`; the GET should be allowed and is refused.

Their request check does not defer either: `ModelWorkflow._authorize_request`
(a PUT's, through `write`) and `ModelWorkflow.delete` ask
`access.authorize_request` strictly before the lookup, where `stored` is
null, so the spec's headline condition refuses the owner of the row on PUT
and DELETE (fails closed). Only scrud's resource, family and UI item routes
defer (`core.requirements.checking_item_request`, DRF `ItemRequestDefers`);
an own model's PUT needs `stored == null || stored.title == requester.iri`
today (README, "Conditions that read the requester and the operation"). That
form is unsafe on an own model's DELETE: its object check reads `stored` as
null as well (no write record; `_content()` of a model instance is `None`), so
the condition is true for every holder of the grant (the fix wave's re-review
probe: a non-owner's DELETE answered 204). An own-model DELETE cannot be
conditioned on `stored` until this is fixed. Fix: run
an own model's item request check under `before_the_lookup` and pass what it
cannot decide to `_stored_check` (which must then read `stored`), or give it
`stored` by looking the row up first. Test (the final review's probe): on
`tests.own_model_urls`, grant `http.GET` on `ARTICLE` and its list, and
`http.PUT` and `http.DELETE` on `ARTICLE` conditioned on
`stored.title == requester.iri`; as the owner of an article titled with
their IRI, `PUT /api/articles/<pk>/` with the same title and
`DELETE /api/articles/<pk>/` should answer 200 and 204, and answer 403 today.

Fixed in d035acf ("fix: an own model's item routes, write and delete decide
stored conditions on the row"): `ModelWorkflow.covered` asks an item
route's request check before the lookup
(`core.requirements.decided_before_the_lookup`, under `before_the_lookup`)
and decides what it cannot there on the row the route names, running the
hook under `core.facts.after_the_lookup` (`stored` the row, `proposed` a
PUT's body; a refusal there is a 404 for a non-reader); `write` and
`delete` leave it to their object check on the row as locked; and a
governed model's row reads as its workflow state
(`core.transitions.governed_state`), any other model instance as its
`to_cel()` or `{}`, never null, so the `stored == null || ...` form no
longer opens a DELETE (on DRF's `GenericViewMixin` views either, whose
strict request check is follow-up `own-model-drf-request-check`; at d035acf
its PUT's object check still read null facts, fixed in 7c3e090). Tests:
`tests/test_own_model_facts.py` (the probe:
`::test_the_unlooked_form_no_longer_lets_anyone_delete`; the owner's PUT
and DELETE: `::test_the_owner_puts_and_deletes_under_a_plain_stored_condition`).

Fix round 1, 7c3e090 ("fix: own models' covered routes decide on the row's
fields; DRF GenericViewMixin's PUT reads its row"): DRF's
`GenericViewMixin` object check runs under `reading_stored`, so its PUT
reads the row as `stored` too (at d035acf a non-owner's PUT under the
`stored == null || ...` form still answered 200); `ModelWorkflow.covered`
decides on the row what it cannot decide before the lookup, a field the
request lacks included (the row's `to_cel()` fields), as `write` and
`delete` do; a check decided before the lookup looks nothing up. Writes
served by scoped-rbac's blocks without `covered` remain follow-up
`own-model-blocks-unmarked-writes`. Tests: `tests/test_own_model_facts.py`
`::test_a_drf_own_models_put_is_not_opened_by_the_unlooked_form`,
`::test_a_covered_get_decides_a_plain_field_on_the_row`,
`::test_a_decided_request_check_looks_nothing_up_again`.

Fix round 2, 969b27b ("fix: covered's missing-row hook reads its row; DRF
GenericViewMixin PUT/PATCH read the body as proposed"): a deferred covered
request whose row the covered lookup misses runs its hook under
`after_the_lookup` too, so the load's object check reads the row it finds
as `stored` (at 7c3e090 a mismatched lookup or a narrower covered queryset
let the `stored == null || ...` form load a non-owner's row); an item
route without the covered lookup's path parameter raises
`ImproperlyConfigured`. DRF's `GenericViewMixin` PUT and PATCH read the
body as sent as `proposed` (object check: `writing_stored`; request check:
`stored` unknown), so `proposed == null` no longer passes them. Tests:
`tests/test_own_model_facts.py`
`::test_a_lookup_the_covered_layer_cannot_make_is_a_configuration_error`,
`::test_a_row_outside_a_narrower_covered_queryset_is_not_loaded_unchecked`,
`::test_a_drf_own_models_write_never_reads_proposed_as_null`,
`::test_a_drf_own_models_write_reads_its_body_as_proposed`.

Fix round 3, 9e7e6e8 ("fix: a write's facts are only its own checks';
covered fails closed on a missed or mismatched row"): at 969b27b a DRF
`GenericViewMixin` PUT's or PATCH's body was `proposed` in every check
during it, an app's permission class's check of another type included;
`checking_operation`, `writing_stored` and the request check's
`after_the_lookup` now give a write's facts only to checks of its action,
type and item (`WriteFacts.covers`), any other reading null facts. A
covered hook that loads another row than the covered lookup's raises
`ImproperlyConfigured`, and one whose row the covered lookup misses reads
`stored` as unknown. Tests: `tests/test_own_model_facts.py`
`::test_a_drf_writes_body_is_no_fact_of_another_types_check`,
`::test_a_hook_loading_another_row_than_the_covered_lookup_is_refused`,
`::test_a_covered_before_of_a_row_its_lookup_misses_reads_stored_as_unknown`.
