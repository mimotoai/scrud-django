# UI create-only list page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The UI's list page shows rows only to a requester who may list them, and answers a requester who may create but not list with the page and no rows.

**Architecture:** `ui.pages._read_list` decides between three answers: listed (today's), withheld (200, no rows, no validators) and refused. `render_collection` renders a withheld page without count or pager and tells wrappers through `listed`. The core's `refusing_unserved` opt-out goes away.

**Tech Stack:** Django, the htmx UI (`scrud_django/ui/`), scoped-rbac grants, safetydance tests.

**Spec:** `docs/superpowers/specs/2026-12-05-ui-create-only-list-design.md`

## Global Constraints

- Rows are shown only when the type serves GET (`core.resources.served_methods`) and the list's request check passes (`core.resources.check_request(..., list_route=True)`).
- Withheld means: 200; no `ETag`, no `Last-Modified`; no count, no pager; `?page=` and content-filter parameters ignored (never 404); no 304 or 412.
- "May create" is POST in `core.resources.allowed_methods_for(request, resource_type, None, requirement)`.
- A requester who may neither list nor create gets the request check's refusal, or 405 for a type that serves GET to nobody; never a withheld page.
- No API answer changes (ninja, DRF); `tests/test_front_end_parity.py` stays as it is.
- CLAUDE.md test conventions; a flipped assertion gets explicit new assertions and the commit message says why. Commit subjects end with `(#59)`.

## Review Focus

1. A create-only requester's `?page=99` and content-filter query: 200 withheld, not 404 or 400.
2. A conditional GET (`If-None-Match: *`, `If-Modified-Since`) on a withheld page: 200 withheld, never 304 or 412.
3. A requester holding both grants on a type that serves GET: rows exactly as before (count, pager, ETag).
4. An anonymous requester when anonymous may not create: today's refusal, unchanged.
5. An embed (`render_list`) for a create-only requester: withheld, no rows.

Each is a test in Task 1.

---

### Task 1: The list page withholds rows from a requester who may create but not list

**Files:**
- Modify: `scrud_django/ui/pages.py` (`_read_list`)
- Modify: `scrud_django/ui/render.py` (`render_collection`), `scrud_django/ui/builtins/collection.html`
- Modify: `scrud_django/core/lists.py` (remove `refusing_unserved` from `readable_queryset`, `listed_rows`, `list_queryset`, and their docstrings)
- Modify: `docs/follow-ups.md` (remove `ui-unserved-list` and every link to its anchor), `docs/release-notes.md`, `README.md` (the UI section, where it describes the list page), `CLAUDE.md` only if it names the opt-out
- Test: `tests/test_family_ui.py`, plus a UI test module for code types if the page's existing tests live elsewhere (`grep -rln "scrud_ui:list\|render_list" tests`)

**Interfaces:**
- Produces: the collection wrapper context key `listed: bool` (true on every listed page).
- Removes: the `refusing_unserved` keyword (unreleased, added in !38).

- [ ] **Step 1: Write the failing tests**

Use a type that serves GET and POST (a family type, or a code type with no `methods`), with grants given as the existing tests give them (`tests/test_core_lists.py` `user_with`, `tests/test_conditional_create.py` `client_with`), and one stored resource whose content holds a marker string:

| Requester | Request | Answer |
|---|---|---|
| create grant only | list page GET | 200; marker absent; no `scrud-count` element, no pager; no `ETag`, no `Last-Modified` |
| create grant only | list page HEAD | 200, empty body, no `ETag` |
| create grant only | GET `?page=99` | 200 withheld |
| create grant only | GET with `If-None-Match: *` | 200 withheld |
| create grant only | embed (`render_list`) | 200, marker absent |
| create grant only | POST of a valid body to the page | created as today |
| list and create grants | list page GET | 200, marker present, count, `ETag` as before |
| no grants | list page GET | the status today's tests pin for it (403), unchanged |

Also:
- A stored collection wrapper whose template prints `listed` renders `False` on the withheld page and `True` on a listed one. Follow how the existing wrapper tests store one (`grep -rn "scrud:collection" tests`).
- `test_the_list_page_of_a_family_that_serves_no_get_is_served_by_the_page` (`tests/test_family_ui.py`) is renamed `..._withholds_its_rows` and now asserts 200 with the marker absent and no `ETag`, for a granted requester. Its API assertion (405) stays.
- A family whose `methods` are `{"PUT", "DELETE", "OPTIONS"}` (serves neither GET nor POST on its list): the list page GET for a granted requester is 405.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_family_ui.py -q`
Expected: FAIL (a create-only requester gets 403; the `{"POST","OPTIONS"}` page shows the marker).

- [ ] **Step 3: Implement**

- `_read_list`: may list → today's code, calling `list_queryset` without the opt-out. Else ask `allowed_methods_for`; POST in it → the withheld answer, without reading any row. Else re-raise the list check's refusal, or answer the 405 for a type that serves GET to nobody.
- `render_collection`: a withheld page has no children, count or pager, and `listed` is false; `collection.html` leaves out the count and the pager when `listed` is false.
- Remove `refusing_unserved` and the follow-up; add a release-notes line under the unreleased type-families entry; update the README's description of the list page.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest -q`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run --group docs sphinx-build -W -b html docs docs/_build`
Expected: all pass or clean.

- [ ] **Step 5: Commit**

```bash
git commit -m "feat(ui): the list page withholds rows from a requester who may create but not list (#59)"
```

Say in the body why the `{"POST","OPTIONS"}` page test flips (owner decision on `ui-unserved-list`).
