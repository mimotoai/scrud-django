# Action Policies Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stored `ActionPolicy` resources whose rules, triggered by a write's workflow changes, are recorded in the write's transaction and sent later by the outbox, starting with an email kind.

**Architecture:** Everything new lives in the opt-in app `scrud_django/outbox/` (models `ActionRun`, `ActionDelivery`; modules `policies`, `kinds`, `triggers`, `recording`, `resolution`, `sending`), plus the core wiring that serves the `ActionPolicy` type on ninja (`ninja/api.py`) and DRF (`drf/urls.py`, new `drf/outbox.py`). A `scrud_post_save` receiver matches rules against the write's `WorkflowDecision` and writes `ActionRun` rows; `send_actions` claims runs under a lease and decides recipients from the instance as it is then.

**Tech Stack:** Django, django-ninja, DRF (extra), django-scoped-rbac 0.14 (`scoped_rbac.iris`, `scoped_rbac.cel`), cel_expr_python, safetydance tests, pytest-django.

**Spec:** `docs/superpowers/specs/2026-12-12-action-policies-design.md` (read it first; section numbers below are its).

## Global Constraints

- Python 3.11–3.13; code must work on SQLite, PostgreSQL, MySQL and MariaDB.
- `scrud_django/outbox/` imports nothing from `rest_framework`; `scrud_django/core/` stays framework neutral (`tests/test_core_imports.py`).
- Type IRI `http://api.openteams.com/json-ld/ActionPolicy`, slug `action-policies`. Do not alter any `api.openteams.com` IRI.
- Problem type `https://api.openteams.com/http-problem/action-policy-invalid`, title `Invalid action policy`, code `action_policy_invalid`, status 400.
- `SCRUD_OUTBOX` keys added: `BASE_URL` (default unset), `API_VERSION` (default unset: the unversioned API), `ACTION_KINDS` (default `{"email": "scrud_django.outbox.kinds.EmailKind"}`), `ACTION_MAX_ATTEMPTS` (default 5), `ACTION_LEASE` (seconds, default 300).
- Check ids: `scrud_django.E022` (malformed `ACTION_KINDS`, `ACTION_MAX_ATTEMPTS`, `ACTION_LEASE` or `BASE_URL`), `E023` (`API_VERSION` naming no routed version); database Warnings `W016` (policy names a kind the setting lacks), `W017` (`resource_type` not registered), `W018` (no workflow policy in effect for the type in the policy's context), `W019` (action policies stored, no `BASE_URL`). (`W014` is reserved by an earlier plan; skip it.)
- `SCRUD_WORKFLOW_ACTIONS`, `OutboxEvent`, `TYPES`, `DELIVER` and every existing test behave unchanged, except W010's message text (Task 8).
- Tests: safetydance idiom, `@pytest.mark.django_db` then `@test_context`; steps only in `tests/steps.py`; signal receivers connected per test; settings in `tests/settings.py::SETTINGS`.
- `ruff format` with `quote-style = "preserve"`; run ruff on touched files only.
- Commit subjects end with `(#63)`; every commit message ends with the line `Claude-Session: https://claude.ai/code/session_01SAZeWtHQURSMBSQ2JoHj9e`. Never push.
- Migration: `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run` clean after Task 1.

## Review Focus

1. **A resource in several contexts** (`"rbac_context": ["org", "legal"]`) with an action policy in one: only that context's decision entry triggers, and the run records that context. Test in Task 5.
2. **A template reading a property the content lacks** (`{{ resource.missing }}`): renders empty, sends, run `done`. Test in Task 2.
3. **The governed type or its definition removed after a run was recorded** (`ResourceType` row gone, or the resource deleted): run `skipped` with reason `deleted`, never a crash or `failed`. Test in Task 7.
4. **A recipient with an empty `email`**, and one IRI listed twice plus the actor: the empty one is dropped (logged), the duplicate sent once, the run `done`. Test in Task 6/7.
5. **A sender process that never served a request** (hooks not loaded): `send_actions` calls `core.types.ensure_hooks_loaded()` before deciding GET, so a type's `object_checks` refuse as on the route. Test in Task 6.

---

### Task 1: Settings, error, models and the sender's request

**Files:**
- Modify: `scrud_django/outbox/conf.py`, `scrud_django/outbox/models.py`, `scrud_django/exceptions.py`
- Create: `scrud_django/outbox/migrations/0003_actionrun_actiondelivery.py` (generated), `scrud_django/outbox/requests.py`
- Test: `tests/test_action_models.py`

**Interfaces:**
- Produces (`outbox/conf.py`): `base_url() -> str | None`, `api_version() -> str | None`, `action_kind_paths() -> dict[str, str]`, `max_attempts() -> int`, `lease_seconds() -> int`, `records_events() -> bool` (TYPES well formed and non-empty), `DEFAULT_ACTION_KINDS`. Each reads `outbox_settings()` at call time, returns the default for a missing key, and raises `ImproperlyConfigured` for a malformed value (`ACTION_KINDS` not a mapping of str to str; `ACTION_MAX_ATTEMPTS`/`ACTION_LEASE` not a positive int; `BASE_URL` not an absolute http(s) URL; `API_VERSION` not a str).
- Produces (`exceptions.py`): `ActionPolicyInvalidError(detail)`, modelled on `TypeFamilyInvalidError`.
- Produces (`outbox/models.py`): `ActionRun` with `Status(TextChoices)`: `PENDING="pending"`, `SENDING="sending"`, `DONE="done"`, `SKIPPED="skipped"`, `FAILED="failed"`; fields `type_uri` (Text), `resource_pk` (Char 255), `context` (Text), `policy_pk` (Char 255), `rule` (JSON), `trigger` (JSON), `user_id` (Char 255, null), `api_label` (Char `MAX_LABEL_LENGTH`, null), `status` (Char 8, default pending), `claim` (Char 32, blank: the lease's token, a uuid4 hex), `claimed_until` (DateTime, null), `attempts` (PositiveInteger, 0), `last_error` (Text, blank), `reason` (Char 32, blank), `created_at` (auto_now_add), `finished_at` (DateTime, null); `Meta.indexes = [Index(fields=["status", "id"])]`. `ActionDelivery`: `run` (FK `ActionRun`, CASCADE, `related_name="deliveries"`), `user_id` (Char 255), `delivered_at` (auto_now_add); `UniqueConstraint(fields=["run", "user_id"], name="scrud_outbox_action_delivery_once")`.
- Produces (`outbox/requests.py`): `outbox_request(user=None) -> HttpRequest`: a GET request (method settable by callers) whose `scheme` and `get_host()` come from `base_url()` without consulting `ALLOWED_HOSTS` (override `get_host` and `_get_scheme`, as `core/moves.py`'s `_AskingRequest` does); with no `BASE_URL`, `get_host()` raises `ImproperlyConfigured("SCRUD_OUTBOX['BASE_URL'] is not set")`. `.user` is `user` or `AnonymousUser()`.

- [ ] **Step 1: Write the failing tests** in `tests/test_action_models.py`: `test_settings_defaults` (no `SCRUD_OUTBOX`: `action_kind_paths() == {"email": "scrud_django.outbox.kinds.EmailKind"}`, `max_attempts() == 5`, `lease_seconds() == 300`, `base_url() is None`, `api_version() is None`); `test_malformed_settings_raise` parametrized over `{"ACTION_MAX_ATTEMPTS": 0}`, `{"ACTION_LEASE": "5"}`, `{"ACTION_KINDS": ["email"]}`, `{"BASE_URL": "localhost"}` → `ImproperlyConfigured`; `test_a_delivery_is_unique_per_run_and_user` (second `ActionDelivery(run, "7")` raises `IntegrityError` inside `transaction.atomic()`); `test_outbox_request_takes_base_url` (`BASE_URL="https://checklists.example:8443"` → `request.get_host() == "checklists.example:8443"`, `request.scheme == "https"`, host not in `ALLOWED_HOSTS` still accepted); `test_outbox_request_without_base_url_has_no_host`.
- [ ] **Step 2: Run** `uv run pytest tests/test_action_models.py -q` — expect import errors / failures.
- [ ] **Step 3: Implement** the conf functions, `ActionPolicyInvalidError`, the two models, and `outbox_request`; generate the migration with `uv run python manage.py makemigrations scrud_django_outbox -n actionrun_actiondelivery`.
- [ ] **Step 4: Run** `uv run pytest tests/test_action_models.py tests/test_outbox.py -q` and `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run` — PASS, "No changes detected".
- [ ] **Step 5: Commit** `feat(outbox): action run models, settings and the sender's request (#63)`.

### Task 2: Action kinds and the email kind

**Files:**
- Create: `scrud_django/outbox/kinds.py`
- Test: `tests/test_action_kinds.py`

**Interfaces:**
- Consumes: `action_kind_paths()` (Task 1).
- Produces: `@dataclass(frozen=True) class Action` with `recipient` (user), `recipient_iri: str`, `resource: Mapping`, `href: str | None`, `type_uri: str`, `resource_pk: str`, `trigger: Mapping`, `config: Mapping`, `run` (an `ActionRun`, may be `None` in tests); `class ActionKind(Protocol)`: `validate(self, config) -> list[str]`, `deliver(self, action: Action) -> None`; `action_kinds() -> dict[str, ActionKind]` (instances built from `action_kind_paths()`, cached keyed by that mapping's value so `override_settings` takes effect); `kind_named(name: str) -> ActionKind | None`; `class EmailKind`.
- EmailKind rules (spec §5): `config` must be a mapping with exactly the string keys `subject` and `body` (others are a reason: no `to`, no `from`); each compiles with `django.template.Engine(loaders=[], autoescape=False)` (`TemplateSyntaxError` text is a reason; `{% include %}`/`{% extends %}` fail at render, which `deliver` raises). Render context: `resource`, `href`, `trigger`, `type_uri`, `recipient` = `{"iri": recipient_iri, "name": user.get_full_name() or user.get_username()}`. Subject: rendered, whitespace runs (newlines included) collapsed to one space, stripped. Empty `user.email`: `deliver` raises `NoAddress` (a `ValueError` subclass defined here; the sender treats it as "dropped", Task 7). Send with `django.core.mail.send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email])`.

- [ ] **Step 1: Write the failing tests:** `test_default_kinds_has_email` (`isinstance(kind_named("email"), EmailKind)`, `kind_named("sms") is None`); `test_email_validate_accepts_subject_and_body` (`== []`); `test_email_validate_reasons` parametrized: missing body, `{"subject": 1, "body": "x"}`, extra key `"to"`, `"{% if %}"` syntax error — each returns a non-empty list naming the field; `test_email_delivers_rendered_mail` (locmem `mail.outbox`: one message, `to == [user.email]`, `from_email == settings.DEFAULT_FROM_EMAIL`, subject `"Buy milk waiting"` from `"{{ resource.title }}\n waiting"`, body contains `href` and `recipient.name`); `test_email_missing_variable_renders_empty` (Review Focus 2: `"{{ resource.missing }}!"` → body `"!"`); `test_email_include_is_refused_at_render` (`{% include "x.html" %}` → `deliver` raises `TemplateDoesNotExist`); `test_email_without_address_raises_no_address`; `test_action_kinds_follows_override_settings` (a test kind path in `tests/action_kinds.py`, new helper module).
- [ ] **Step 2: Run** `uv run pytest tests/test_action_kinds.py -q` — FAIL.
- [ ] **Step 3: Implement** `kinds.py`.
- [ ] **Step 4: Run** the same — PASS.
- [ ] **Step 5: Commit** `feat(outbox): action kinds and the email kind (#63)`.

### Task 3: `ActionPolicy` validation and recipient expressions

**Files:**
- Create: `scrud_django/outbox/policies.py`, `scrud_django/static/ActionPolicy-schema.json`, `scrud_django/static/ActionPolicy-ld.json`
- Test: `tests/test_action_policy_validation.py`

**Interfaces:**
- Consumes: `kind_named` (Task 2), `ActionPolicyInvalidError` (Task 1), `scrud_django.workflow.CEL_ENVIRONMENT`, `scoped_rbac.cel.compile_expression` / `InvalidExpression` (as `workflow.py` imports them).
- Produces: `ACTION_POLICY_TYPE_URI`, `ACTION_POLICY_SLUG = "action-policies"`; `prepare_action_policy_write(request, resource_type, body, *, instance, using) -> Mapping` (the `TypeOptions.prepare_write` contract, `core/types.py:198`); `compile_to(expression: str)` (cached by text; raises `ActionPolicyInvalidError`); `recipients_of(expression: str, content: Mapping, trigger: Mapping) -> list[str]`; `stored_action_policies(type_uri: str, contexts: Iterable[str], using: str) -> list[Resource]`; `outbox_type_specs() -> list[TypeSpec]` (`[]` unless `apps.is_installed("scrud_django.outbox")`; else one `registration.json_resource_type_spec(ACTION_POLICY_TYPE_URI, ACTION_POLICY_SLUG, revision="1", options=TypeOptions(prepare_write=prepare_action_policy_write, ui_authorization="core"), schema_func=..., context_func=...)`, as `families.family_type_specs()` builds its specs).
- Validation (each an `ActionPolicyInvalidError` naming the rule's index and field): `rbac_context` a string if present (a list refused); `resource_type` a string naming a registered `ResourceType` on `using` that is not an own model's IRI (no row → refused); on update, `resource_type` equal to the stored one; `name` absent or a non-empty string; `rules` a non-empty list; each rule a mapping with `on` exactly one of `{"transition": str}`, `{"enter": str}` (a transition name starting `__` only `__INITIALIZE__`, `__SAME_STATE__`, `__OVERRIDE__`); `to` a string that compiles; `only_if_may_act` a bool if present; `kind` a name `kind_named` knows; `config` whatever that kind's `validate` accepts (its reasons joined into the message). The JSON Schema covers shapes only; the hook gives the readable messages.
- `recipients_of`: compile, evaluate raw with `compiled.eval(data={"content": content, "trigger": trigger})`; read `.type()`/`.value()`; accept a STRING, or a LIST whose items (each unwrapped with its own `.value()`) are all strings; anything else, an ERROR result or an exception → `[]` with a WARNING on `scrud_django.workflow_actions` naming the expression. Order kept, duplicates removed.

- [ ] **Step 1: Write the failing tests:** `test_recipients_of_string`, `test_recipients_of_list_dedupes` (`["a", "b", "a"]` → `["a", "b"]`), `test_recipients_of_null_missing_key_and_non_string_give_none` (parametrized: `null`, `content.nope["x"]`, `1`, `[1]`), `test_recipients_of_spec_example` (the spec §1 expression over `{"assignees": {"filling": "u1", "*": "u2"}}` with `trigger.state` `"filling"` → `["u1"]`, `"review"` → `["u2"]`, `null` → `[]`); `test_prepare_accepts_the_spec_example`; `test_prepare_refuses` parametrized over each validation rule above (assert `ActionPolicyInvalidError` and a substring of its detail, e.g. `"rules[0].on"`); `test_prepare_refuses_resource_type_change_on_update`; `test_outbox_type_specs_empty_without_the_app` (`override_settings(INSTALLED_APPS=[...without outbox])`).
- [ ] **Step 2: Run** `uv run pytest tests/test_action_policy_validation.py -q` — FAIL.
- [ ] **Step 3: Implement** `policies.py` and the two static documents (schema: object with `rbac_context` string, `resource_type` string, `name` string, `rules` array of objects with `on`, `to`, `only_if_may_act`, `kind`, `config`; required `resource_type`, `rules`; `rbac_context` placed as E018 expects, as `TypeFamily-schema.json` does).
- [ ] **Step 4: Run** the same — PASS.
- [ ] **Step 5: Commit** `feat(outbox): ActionPolicy validation and recipient expressions (#63)`.

### Task 4: Serving `action-policies/` on ninja and DRF

**Files:**
- Modify: `scrud_django/ninja/api.py` (`api()` gains `action_policies: bool = True`; its spec list adds `*(outbox_type_specs() if action_policies else ())` after `ui_specs()`; `based_on` carries it as it carries `families`), `scrud_django/drf/urls.py`
- Create: `scrud_django/drf/outbox.py` (`ActionPolicyViewSet(UIContentValidationMixin, ResourceViewSet)` with `prepare_write = staticmethod(prepare_action_policy_write)`, decorated `@scrudful_viewset`; `action_policy_urls()` registering `outbox_type_specs()` with `resource_type_urls`, as `drf/families.py:family_resource_type_urls` does). `drf/urls.py` extends with it `if apps.is_installed("scrud_django.outbox")`, before `family_urls()`.
- Test: `tests/test_action_policy_routes.py`

**Interfaces:**
- Consumes: `outbox_type_specs`, `prepare_action_policy_write` (Task 3).
- Produces: route `action-policies-list` / `-detail` on every API with the outbox installed; `api(..., action_policies=False)` serves none.

- [ ] **Step 1: Write the failing tests** (take the `front_end` fixture, so both run): `test_post_a_valid_policy_is_201` (an admin holding `http.POST` on `ACTION_POLICY_TYPE_URI` in "org"; body the spec §1 example with `resource_type` `tests://ToDo`); `test_post_an_invalid_policy_is_400_problem` (bad `to`: status 400, `type` the action-policy-invalid IRI, detail names `rules[0].to`); `test_put_changing_resource_type_is_400`; `test_writing_needs_a_grant_on_action_policy` (no grant → 403; grants on the governed type alone don't help); `test_api_without_action_policies_serves_none` (a URLconf `tests/no_action_policies_urls.py` with `api(action_policies=False)` → 404). Add the exchange to `tests/test_front_end_parity.py`'s replay list if it keeps one per built-in-like type.
- [ ] **Step 2: Run** `uv run pytest tests/test_action_policy_routes.py -q` — FAIL (404).
- [ ] **Step 3: Implement** the wiring above; update `api()`'s docstring.
- [ ] **Step 4: Run** `uv run pytest tests/test_action_policy_routes.py tests/test_type_specs.py tests/test_front_end_parity.py -q` and `SCRUD_TEST_NO_DRF=1 uv run pytest tests/test_action_policy_routes.py -q` — PASS.
- [ ] **Step 5: Commit** `feat: serve action-policies on ninja and DRF (#63)`.

### Task 5: Triggers and recording runs in the write's transaction

**Files:**
- Create: `scrud_django/outbox/triggers.py`, `scrud_django/outbox/recording.py`
- Modify: `scrud_django/outbox/apps.py` (connect `record_action_runs` to `scrud_post_save`, `dispatch_uid="scrud_django.outbox.actions"`)
- Test: `tests/test_action_triggers.py` (unit, over hand-built `ContextDecision`s), `tests/test_action_recording.py`

**Interfaces:**
- Consumes: `ContextDecision`, `WorkflowDecision`, `TransitionData`, `OVERRIDE` (`core/decisions.py`, `workflow.py`); `stored_action_policies` (Task 3); `ActionRun` (Task 1); `write_alias` (`core/signals.py`); `scoped_rbac.iris.user_iri`, `outbox_request` (Task 1).
- Produces (`triggers.py`): `states_entered(entry: ContextDecision) -> frozenset[str]` (spec §2: transition present, not leaving, and `entering` or `prior_state != proposed_state`; `__OVERRIDE__` only with a non-`None` `proposed_state`; an error entry → empty); `@dataclass(frozen=True) class Trigger(context, state, transition, prior_state, leaving, actor)` with `as_json() -> dict` (keys exactly `context`, `state`, `transition`, `prior_state`, `leaving`, `actor`); `triggers_for(on: Mapping, entry: ContextDecision, actor: str | None) -> list[Trigger]`: `{"transition": n}` → one trigger when `entry.transition.transition == n` (leaving included), its `state` the one state entered if exactly one, else `None`; `{"enter": "*"}` → one per state entered (sorted, so order is deterministic); `{"enter": s}` → one if `s` entered.
- Produces (`recording.py`): `record_action_runs(sender, **kwargs) -> None`: returns before any query unless `sender is Resource` and `kwargs["decision"]` is not `None`; looks up `stored_action_policies(type_uri, [e.context for e in decision.contexts if e.context is not None], using)` (a decision context of `None` matches no policy); for each policy (in pk order), rule (in list order) and decision entry whose `context` equals the policy's `rbac_context` (absent → `""`), creates one `ActionRun` per trigger on `write_alias(sender, kwargs)` with `rule` a deep copy, `trigger=t.as_json()`, `user_id` as `outbox.receivers.user_id`, `api_label=decision.api_label`. `actor` is `user_iri(outbox_request(), user)` for an authenticated user, else `None`.

- [ ] **Step 1: Write the failing trigger tests:** `test_create_enters_its_initial_state`; `test_a_transition_enters_its_target`; `test_same_state_enters_nothing_but_triggers_same_state`; `test_leaving_enters_nothing_and_triggers_its_transition`; `test_move_in_enters`; `test_override_enters_only_with_a_proposed_state`; `test_an_error_entry_triggers_nothing`; `test_enter_star_fires_once_per_state_entered` (a stub entry whose `states_entered` is monkeypatched to `{"a", "b"}` → two triggers, `a` then `b`); `test_trigger_json_keys`.
- [ ] **Step 2: Write the failing recording tests** (`tests://ToDo` under its default flow, `TODO` as in `tests/test_outbox.py`, policy stored with `ResourceRegistration.register(..., "action-policies")`): `test_a_create_records_one_run_for_enter_star` (fields: `type_uri`, `resource_pk`, `context == "org"`, `trigger["state"] == "not started"`, `trigger["transition"] == "__INITIALIZE__"`, `status == "pending"`); `test_an_api_put_records_the_transition_and_the_actor` (`front_end`; `start` → run with `trigger["actor"] == user_iri(...)`); `test_a_rolled_back_write_records_none`; `test_a_policy_in_another_context_records_none`; `test_only_the_policys_context_records` (Review Focus 1: content in `["org", "legal"]`, policy in "legal" → one run, `context == "legal"`); `test_several_policies_record_each`; `test_the_rule_is_a_snapshot` (edit the policy after the write; the run's `rule` unchanged); `test_a_type_without_policies_records_none`; `test_an_own_model_write_makes_no_query` (`django_assert_num_queries(0)` around calling the receiver with a non-`Resource` sender); `test_a_run_is_written_on_the_writes_database` (`databases=["default", "other"]`, as `tests/test_outbox.py:321`).
- [ ] **Step 3: Run** `uv run pytest tests/test_action_triggers.py tests/test_action_recording.py -q` — FAIL.
- [ ] **Step 4: Implement** `triggers.py`, `recording.py`, and connect in `apps.py`.
- [ ] **Step 5: Run** the two files and `tests/test_outbox.py` — PASS.
- [ ] **Step 6: Commit** `feat(outbox): record action runs from a write's workflow decision (#63)`.

### Task 6: Deciding a run: still there, recipients, GET, may act, link

**Files:**
- Create: `scrud_django/outbox/resolution.py`
- Test: `tests/test_action_resolution.py` (reuse `tests/test_my_work.py`'s pattern: a code family, `store_defined_type`, a two-state flow `filling --submit--> awaiting` in "org", the Participant grant with `ASSIGNEE_ACTS`; move shared helpers into `tests/fixtures.py` if both modules need them)

**Interfaces:**
- Consumes: `recipients_of` (Task 3); `workflow_policies_for` and `WorkflowAmbiguousStateError` (`workflow.py`); `rbac_contexts_of`; `readable_content`, `requirement_for`, `content_of`, `as_get` (core, as `core/my_work.py:_readable` uses them); `may_act_on` (`core/moves.py`); `type_reverse` (`core/urls.py`); `serving_as`, `versions` (`core/versions.py`); `ensure_hooks_loaded` (`core/types.py`); `scoped_rbac.iris.user_from_iri`; `api_version`, `outbox_request` (Task 1).
- Produces:
  - `class Skip(Exception)` with `.reason: str` (one of `"deleted"`, `"context left"`, `"state left"`, `"no workflow"`).
  - `load_instance(run: ActionRun, using: str) -> Resource` (raises `Skip("deleted")` when the type row or the resource is gone).
  - `states_in_context(resource: Resource, context: str) -> frozenset[str]` (the states of the content under the policy in effect in `context`: one, or `matching_states` when ambiguous; `Skip("no workflow")` when none applies; `ImproperlyConfigured` propagates).
  - `check_still_there(run, resource) -> frozenset[str]` (spec §4 step 2: for an `enter` rule, `Skip("context left")` unless `run.context in rbac_contexts_of(content)`, `Skip("state left")` unless `run.trigger["state"]` in `states_in_context`; returns the states for step 5; for a transition rule returns `states_in_context` without skipping on state).
  - `@dataclass(frozen=True) class Recipient(user, iri: str)`.
  - `resolve_recipients(run, resource, states: frozenset[str], request) -> list[Recipient]`: `recipients_of(run.rule["to"], content, run.trigger)`; each IRI through `user_from_iri(request, iri)`; drop `None` and `not user.is_active` (INFO log, naming run pk and IRI); drop users who may not GET (`readable_content(as_get(asking), content, requirement_for(resource.resource_type))` with `asking` an `outbox_request(user)`); with `run.rule.get("only_if_may_act")`, keep only users whose `may_act_on(user, resource, grants_only=True, like=request).exits` has a move with `from_state in states` and `answer is not Answer.NO`. One recipient per user pk.
  - `instance_href(resource, request) -> str | None` (`type_reverse(resource.resource_type, "detail", key=resource.pk, request=request)`; check the route exists in the serving API first so no ERROR is logged; `None` without `BASE_URL`).
  - `serving_outbox_version()` → a context manager: `ensure_hooks_loaded()`, then `serving_as(api_version())`; `ImproperlyConfigured` when `api_version()` names a label not in `versions()`.

- [ ] **Step 1: Write the failing tests:** `test_deleted_instance_skips` and `test_deleted_type_skips` (Review Focus 3); `test_context_left_skips`; `test_state_left_skips`; `test_no_workflow_skips`; `test_ambiguous_content_counts_its_matching_states`; `test_transition_rule_is_not_skipped_when_state_changed`; `test_recipient_from_assignees_is_resolved`; `test_unknown_iri_and_inactive_user_are_dropped`; `test_duplicate_iri_resolves_once` (Review Focus 4); `test_recipient_without_get_is_dropped` (Participant without `get`); `test_only_if_may_act_drops_a_user_without_an_exit` (assignee of `awaiting`, which has no exit); `test_only_if_may_act_keeps_a_depends_exit`; `test_superuser_is_asked_by_grants_only`; `test_get_follows_the_api_versions_object_checks` (a type with `TypeOptions(object_checks=...)` refusing under version `v1`; `API_VERSION="v1"` → dropped; Review Focus 5: call from a fresh `core.types` hook state, relying on `ensure_hooks_loaded`); `test_href_is_the_instances_detail_url` (`BASE_URL` set → absolute URL under that host); `test_href_none_without_base_url`; `test_api_version_naming_no_version_raises`.
- [ ] **Step 2: Run** `uv run pytest tests/test_action_resolution.py -q` — FAIL.
- [ ] **Step 3: Implement** `resolution.py`.
- [ ] **Step 4: Run** the same — PASS.
- [ ] **Step 5: Commit** `feat(outbox): decide an action run's recipients when it is sent (#63)`.

### Task 7: `send_actions`: claiming, leases, deliveries and retries

**Files:**
- Create: `scrud_django/outbox/sending.py`
- Modify: `scrud_django/outbox/__init__.py` (lazy `send_actions`, beside `send_events`)
- Test: `tests/test_action_sending.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 6; `acting_as` (`core/signals.py`); the run's `user_id` → user (by pk) for `acting_as`.
- Produces: `send_actions(batch: int = 100) -> int` (runs finished: done, skipped or failed); `claim_runs(batch: int, using: str) -> list[tuple[int, str]]` (pk, claim token); `work_run(pk: int, claim: str, using: str) -> None`.
- Algorithm (spec §4): `claim_runs` in one `transaction.atomic(using)`: `select_for_update(skip_locked=features.has_select_for_update_skip_locked)` of runs `status=PENDING` or (`status=SENDING` and `claimed_until < now`), `order_by("pk")[:batch]`; set `status=SENDING`, `claim=uuid4().hex`, `claimed_until=now + lease_seconds()`; commit. `work_run`, outside a transaction, inside `serving_outbox_version()` and `acting_as(actor)`: load (Task 6) → `Skip` → finish `SKIPPED` with `reason`; resolve; build `href`; for each recipient not yet in `run.deliveries`: in `transaction.atomic(using)`, insert `ActionDelivery` (an `IntegrityError` → already delivered, continue), call `kind.deliver(Action(...))`; `NoAddress` from the kind → dropped (logged INFO), the delivery row rolled back; any other exception → rolled back, remembered. All recipients delivered or dropped → `DONE`. A remembered exception, an unknown kind, or `ImproperlyConfigured` from the lookup → `attempts += 1`, `last_error` its text, `status = FAILED` (ERROR log on `scrud_django.workflow_actions`) if `attempts >= max_attempts()` else `PENDING`, `claim=""`, `claimed_until=None`. Every status update is `ActionRun.objects.filter(pk=pk, claim=claim).update(...)`, so a sender whose lease was taken over changes nothing; set `finished_at` on done, skipped and failed.

- [ ] **Step 1: Write the failing tests** (a test kind in `tests/action_kinds.py` recording `(run pk, user pk)` and optionally raising for a named user): `test_a_run_is_delivered_and_done` (email kind, locmem: one mail; `status == "done"`, `finished_at` set, one `ActionDelivery`); `test_send_actions_returns_finished_count`; `test_skipped_runs_record_their_reason`; `test_empty_email_is_dropped_and_the_run_done` (Review Focus 4); `test_a_kind_failing_on_the_second_recipient_keeps_the_first_delivered` (run back to `pending`, `attempts == 1`, `last_error` set; second `send_actions` delivers only to the second recipient); `test_attempts_reaching_the_maximum_fail_the_run` (`ACTION_MAX_ATTEMPTS=2`); `test_unknown_kind_fails_the_run`; `test_an_expired_lease_is_reclaimed_without_resending` (set a run `sending`, `claimed_until` in the past, one `ActionDelivery` for user A → only B delivered); `test_a_live_lease_is_not_reclaimed`; `test_a_stale_sender_cannot_change_a_reclaimed_run` (`work_run` with an old claim token changes nothing); `test_a_failing_run_does_not_hold_up_the_next`; `test_the_kind_runs_as_the_writes_actor` (`acting_user()` inside the test kind is the run's user). Mark `test_two_senders_take_different_runs` `@pytest.mark.skipif` on SQLite (two threads, two connections, `transaction=True`), for PostgreSQL/MySQL/MariaDB.
- [ ] **Step 2: Run** `uv run pytest tests/test_action_sending.py -q` — FAIL.
- [ ] **Step 3: Implement** `sending.py`.
- [ ] **Step 4: Run** the same — PASS.
- [ ] **Step 5: Commit** `feat(outbox): send action runs under a lease, once per recipient (#63)`.

### Task 8: The command and the checks

**Files:**
- Modify: `scrud_django/outbox/management/commands/scrud_outbox_send.py`, `scrud_django/outbox/checks.py`
- Test: `tests/test_outbox.py` (existing command and W010 tests stay; new ones added), `tests/test_action_checks.py`

**Interfaces:**
- Consumes: `send_actions` (Task 7), `send_events`, conf (Task 1), `kind_named` (Task 2), `ACTION_POLICY_TYPE_URI` (Task 3), `workflow_policies_for`, `versions()`.
- Command: options `--batch` (each part), `--actions-only`, `--events-only` (mutually exclusive). Order: validate config (when events will be sent: `DELIVER` set and importable, as today, `CommandError` before anything is sent; events are sent only when `records_events()`), then `send_actions(batch)` unless `--events-only`, then `send_events(deliver, batch)` unless `--actions-only` or nothing records events. Output: `Sent {n} action run(s).` and the existing events line.
- Checks: `check_outbox_types` stays settings-only; W010's message becomes `scrud_django.outbox is installed, but SCRUD_OUTBOX["TYPES"] is unset or empty: it records no write events (action policies run regardless).`. New settings check (no tags): `E022` for any conf accessor raising `ImproperlyConfigured`; `E023` when `api_version()` names no label in `versions()` (after `ensure_hooks_loaded()`; tagged `Tags.urls`). New `@checks.register(checks.Tags.database)` check over the `--database` aliases: `W016`, `W017`, `W018`, `W019` (spec §6), each naming the policy's pk.

- [ ] **Step 1: Write the failing tests:** in `tests/test_outbox.py`: `test_the_command_sends_actions_without_deliver_or_types`; `test_the_command_sends_actions_before_events` (a `DELIVER` that raises: the action run is still `done`, the `CommandError`/exception propagates after); `test_actions_only_and_events_only`; existing `test_the_command_fails_without_deliver` and `test_w010_warns_of_no_types` unchanged except the W010 message assertion, which the commit message explains. In `tests/test_action_checks.py`: `test_e022_for_malformed_action_settings` (parametrized), `test_e023_for_an_unrouted_api_version`, `test_w016_unknown_kind`, `test_w017_unregistered_type`, `test_w018_no_workflow_in_context`, `test_w019_no_base_url`, `test_no_warnings_for_a_good_policy`.
- [ ] **Step 2: Run** `uv run pytest tests/test_outbox.py tests/test_action_checks.py -q` — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same, then `uv run python manage.py check` — PASS, no new warnings in the test settings.
- [ ] **Step 5: Commit** `feat(outbox): send action runs from scrud_outbox_send; action policy checks (#63)`.

### Task 9: The app's scenario end to end, and the documentation

**Files:**
- Create: `tests/test_action_notification.py`
- Modify: `README.md` (new "Action policies" section after "The transactional outbox"; a pointer from "Workflow actions"; the administrative-grants warning beside `WorkflowPolicy`'s), `docs/release-notes.md` (Unreleased), `docs/follow-ups.md` (anchors `action-notification-digest` for several emails per write, `action-shared-state-names` for exits matched by `from_state` across contexts, `action-policy-lookup-cost` for the per-write query), `CLAUDE.md` (one paragraph under Architecture naming the new outbox modules and the core wiring)
- Test: `tests/test_action_notification.py`

**Interfaces:**
- Consumes: everything above.

- [ ] **Step 1: Write the failing end-to-end test** `test_entering_a_state_emails_its_assignee_once`: a family type with the two-state flow in "org" (as Task 6), the spec §1 policy with `only_if_may_act: true` and `to` that also excludes `trigger.actor`; an assignee A of `awaiting` holding the Approver-like grant (a `scrud_workflow` PUT allowing `approve` out of `awaiting`), filler F assigned `filling`. F creates (no mail to F: actor excluded), F submits via the API (`front_end`) → `call_command("scrud_outbox_send", "--actions-only")` → exactly one mail to A, subject rendered, body has the instance's absolute URL under `BASE_URL`; running the command again sends nothing. Second test `test_no_mail_when_the_instance_moved_on`: submit, then move back before sending → the run is skipped `state left`, no mail.
- [ ] **Step 2: Run** `uv run pytest tests/test_action_notification.py -q` — expect PASS if Tasks 1–8 are right; a failure here is a bug in an earlier task: fix it there, with a test in that task's module.
- [ ] **Step 3: Write the README section** (spec §§1–6, the GET rule, at-least-once, the settings table, the checks) with a runnable example; add `tests/test_readme_action_policies.py` if the README's example is code that other README sections pin that way (`tests/test_readme_my_work.py` is the pattern).
- [ ] **Step 4: Run** the full checks: `uv run pytest -q`, `uv run pytest -q --reverse`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run`, `uv run --group docs sphinx-build -W -b html docs docs/_build` — all clean.
- [ ] **Step 5: Commit** `docs: action policies in the README, release notes and follow-ups (#63)`.

PostgreSQL, MySQL and MariaDB suites run after Task 9, before any MR, with the Docker-network runner (each container on its own copy of the tree, timeout 7200), as the standing rule says.
