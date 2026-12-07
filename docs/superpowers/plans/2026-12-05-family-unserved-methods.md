# Family unserved methods Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A family type's list refuses GET and HEAD (405) when its code family's `TypeOptions.methods` leave out GET, and every 405 for a method a type does not serve carries an `Allow` header listing the methods its route serves, alike on ninja and DRF.

**Architecture:** The core decides both. A new `core.resources.route_allow` gives a route's served methods as `Allow` lists them. `core.writes.refuse_unserved` takes the route (`item`) and raises `MethodNotAllowedError` carrying that `Allow` (its `answer_headers`, which both front ends' error handlers already add). `core.lists.readable_queryset` refuses an unserved GET or HEAD right after its request check, as `load_for_read` does for an item. Ninja's family router needs no change; DRF's `FamilyResourceViewSet` refuses the list's GET and HEAD at the same point and answers the core's `Allow` instead of deleting its own.

**Tech Stack:** Django, django-ninja, DRF (the `drf` extra), safetydance tests, pytest.

**Spec:** `docs/follow-ups.md`, section `family-unserved-methods` (on this branch). The follow-up states the defect, the expected answers and the test.

## Global Constraints

- Both front ends answer alike: every new family case goes through the parity harness (`tests/front_ends.py` `parity(case)`) and also asserts its status and `Allow` absolutely.
- `scrud_django/core/` imports nothing from DRF.
- A 405's `Allow` lists the route's served methods, the same for every requester: `served_methods(resource_type, item=item)`, plus `HEAD` wherever `GET` is served and `OPTIONS` always, in `ALLOW_ORDER` (`GET, PUT, POST, DELETE, OPTIONS, HEAD, ...`).
- The refusal stays after the request check (follow-up `core-unserved-order` is unchanged): a requester the request check refuses gets that answer, not 405.
- Plain DRF code types (`ResourceViewSet`, not a family) keep their behaviour; follow-up `drf-prepare-write` stays open.
- CLAUDE.md test conventions: safetydance idiom and decorator order; never weaken an assertion; a changed answer gets explicit new assertions and the commit message says why.
- Commit subjects end with `(#59)`.

## Review Focus

1. A write on a family whose `methods` are `{"POST", "OPTIONS"}`: the list's POST is still 201. `readable_queryset` is also reached for non-GET requests (its `as_get` branch); only a GET or HEAD request is refused there.
2. A family whose `methods` are `{"GET"}` (no HEAD, no OPTIONS named): the item's HEAD and OPTIONS are still served, and the item's PUT is 405 with `Allow: GET, OPTIONS, HEAD`.
3. A requester without the list grant, on a list whose GET is unserved: the request check's answer (401/403), unchanged, never 405.
4. The UI's list page of such a family: refused as it is today (`scrud_django/ui/pages.py`, its own `Allow`), with no 500 and no double refusal.
5. A computed type (GET only) and a code type with no `methods`: list GET and HEAD unaffected on both front ends.

Each line's test is in the task that owns the code: 1, 3 and 4 in Task 2; 2 and 5 in Task 1 (2 and 5's list half in Task 2).

---

### Task 1: The 405 of an unserved method carries the route's `Allow`

**Files:**
- Modify: `scrud_django/core/resources.py` (add `route_allow` beside `served_methods`; `load_for_read` passes `item=True`)
- Modify: `scrud_django/core/writes.py` (`refuse_unserved` signature; `validate_write`'s call)
- Modify: `scrud_django/exceptions.py` (`MethodNotAllowedError`)
- Modify: `scrud_django/drf/families.py` (`refuse_unserved`, `finalize_response`, docstrings)
- Test: `tests/test_families_core.py`, `tests/test_front_end_parity.py`

**Interfaces:**
- Produces: `route_allow(resource_type, *, item: bool) -> tuple[str, ...]` in `scrud_django.core.resources`.
- Produces: `refuse_unserved(resource_type, method: str, *, item: bool) -> None` in `scrud_django.core.writes` (keyword `item` required).
- Produces: `MethodNotAllowedError(method, allow: Sequence[str] = ())`. With `allow` it sets `self.answer_headers = {"Allow": ", ".join(allow)}` on the instance. It must never mutate the class attribute `ScrudException.answer_headers`. Without `allow` (the UI's call in `ui/pages.py`) it behaves as today.

- [ ] **Step 1: Write the failing tests**

In `tests/test_families_core.py`, `test_route_allow_lists_the_served_methods_in_allow_order`, over family types defined with these code-family `methods`:

| `methods` | `item` | `route_allow` |
|---|---|---|
| `{"POST", "OPTIONS"}` | `False` | `("POST", "OPTIONS")` |
| `{"POST", "OPTIONS"}` | `True` | `("OPTIONS",)` |
| `{"GET"}` | `True` | `("GET", "OPTIONS", "HEAD")` |
| `None` | `True` | `("GET", "PUT", "DELETE", "OPTIONS", "HEAD")` |
| `None` | `False` | `("GET", "POST", "OPTIONS", "HEAD")` |

Also a computed type (`TypeOptions.compute`), either route: `("GET", "OPTIONS", "HEAD")`.

In `tests/test_front_end_parity.py`:
- The `hooked-delete` case keeps its 405 and its parity check, and also asserts `Allow: GET, PUT, OPTIONS, HEAD` on both front ends.
- Add an item PUT on a family whose `methods` are `{"GET"}`: 405 with `Allow: GET, OPTIONS, HEAD` on both. Add that family's item HEAD and OPTIONS: served (200 and 204), alike on both.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_families_core.py tests/test_front_end_parity.py -q -k "route_allow or hooked"`
Expected: FAIL (`route_allow` is not defined; the 405 has no `Allow`).

- [ ] **Step 3: Implement**

- `route_allow`: from `served_methods`, with `HEAD` added where `GET` is served and `OPTIONS` always, ordered by `ALLOW_ORDER`.
- `refuse_unserved(..., item=...)` raises `MethodNotAllowedError(method, allow=route_allow(resource_type, item=item))`.
- `load_for_read` passes `item=True`. `validate_write` passes `item=method != "POST"`: POST is served on the list route only, PUT and DELETE on the item route only.
- DRF `FamilyResourceViewSet.refuse_unserved` passes the route (`self.is_item_route()`) and keeps the core error's `allow`. `finalize_response` sets `Allow` to it, instead of deleting the header DRF added.
- Update the docstrings that say the 405 has no `Allow`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest -q`
Expected: all pass, and `SCRUD_TEST_NO_DRF=1 uv run pytest -q` passes too.

- [ ] **Step 5: Commit**

```bash
git commit -m "fix: an unserved method's 405 lists the route's methods in Allow (#59)"
```

Say in the body why `hooked-delete` gains an assertion (RFC 9110 section 15.5.6 requires `Allow` on a 405).

### Task 2: A family's list refuses GET and HEAD its `methods` leave out

**Files:**
- Modify: `scrud_django/core/lists.py` (`readable_queryset`)
- Modify: `scrud_django/drf/families.py` (`check_permissions`, class docstring)
- Modify: `docs/follow-ups.md` (remove `family-unserved-methods` and every link to its anchor)
- Modify: `docs/release-notes.md`, and `README.md` if it describes `methods` on families
- Test: `tests/test_front_end_parity.py`, `tests/test_family_ui.py`

**Interfaces:**
- Consumes: `refuse_unserved(resource_type, method, *, item: bool)` and `route_allow` from Task 1.

- [ ] **Step 1: Write the failing tests**

In `tests/test_front_end_parity.py`, take a family whose code-family `methods` are `{"POST", "OPTIONS"}`, with a granted requester. Each of these cases holds on both front ends, in parity, with absolute assertions:

| Request | Answer |
|---|---|
| list GET | 405, `Allow: POST, OPTIONS` |
| list HEAD | 405, `Allow: POST, OPTIONS`, no body |
| list OPTIONS | 204, `Allow: POST, OPTIONS` |
| list POST of a valid body | 201 |
| list GET by a requester without the list grant | the same status both front ends give such a requester on a family that serves GET (not 405) |

Also:
- A computed type's list GET (family or code type, whichever the parity file already has) is 200 alike on both.
- In `tests/test_family_ui.py`, the UI list page of the `{"POST", "OPTIONS"}` family answers as it did before this change. Read today's answer first and pin it.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_front_end_parity.py -q -k unserved`
Expected: FAIL (list GET and HEAD answer 200).

- [ ] **Step 3: Implement**

- `readable_queryset`: in its GET/HEAD branch, right after `check_request`, call `refuse_unserved(resource_type, "GET", item=False)`. Import it locally, as `check_request` is imported there, to avoid an import cycle.
- DRF `check_permissions`: on the list route, refuse a GET or HEAD (as `"GET"`) after the request check, as it already does on the item route. The list's POST stays in `write_body`. OPTIONS stays always served.
- Update `FamilyResourceViewSet`'s docstring, which says the list's GET is served whatever `methods` say.
- Remove the follow-up and every link to its anchor. Add a release-notes line under the unreleased type-families entry.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest -q`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run --group docs sphinx-build -W -b html docs docs/_build`
Expected: all pass or clean.

- [ ] **Step 5: Commit**

```bash
git commit -m "fix: a family's list refuses the GET its methods leave out (#59)"
```
