# The UI list page for a requester who may create but not list: design

Approved approach: B1 (owner, 2026-12-05). Settles follow-up `ui-unserved-list`; the built-in create form is #66, separately.

## Intent

Types should work as intake forms. Submitters create but may not see what others submitted; later, a UI to explore and analyze the submissions is read by those holding the list grant. Today the UI's list page either refuses a submitter outright (403, no list grant) or shows every row of a type whose `TypeOptions.methods` leave out GET (follow-up `ui-unserved-list`). The page should instead answer such a requester with no rows, so that an author-made collection wrapper carrying a form (the UI has no built-in create form, #66) serves them as an intake form.

## Goals

- The list page (and an embed of it, `ui.pages.render_list`) shows the rows only to a requester who may list them: the type serves GET (`core.resources.served_methods`) and the list's request check passes.
- A requester who may not list but may create (the list's per-requester `Allow`, `core.resources.allowed_methods_for(request, resource_type, None, requirement)`, names POST) gets the page with no rows: 200, the collection wrapper rendered with no items.
- Anyone else gets what they get today on that page: the request check's refusal (401/403), or the page's 405.

## Non-goals

- A built-in create form (#66).
- Any change to the API's answers (ninja or DRF), or to the page's POST.

## Anti-goals (a failure even if it works)

- The withheld page reveals anything about the rows: no count, no pager, no ETag or Last-Modified derived from them, and no 404 for an out-of-range `?page=` (which would reveal how many there are).
- A requester who may list sees fewer rows than before.

## Design

- `_read_list` (`scrud_django/ui/pages.py`) decides once: may list (the type serves GET and the list's request check passes) → today's answer, rows, validators and preconditions. Else, may create (POST in the list's `Allow` for the requester) → the withheld answer. Else → the refusal the request check raised, or, for a type that serves GET to nobody, the API's 405 (`core.writes.refuse_unserved`), answered as the page answers its errors.
- The withheld answer: status 200, no `ETag` or `Last-Modified`, the query's paging and content-filter parameters ignored, no 304 or 412 (there is nothing to compare). Its data is an empty page marked as withheld.
- `render_collection` (`scrud_django/ui/render.py`) renders a withheld page with no children, no count and no pager. Its wrapper context gains `listed` (true on every page that lists rows, false on a withheld one), so a stored wrapper can show its form alone; the built-in `scrud:collection` template leaves out the count and pager when `listed` is false.
- `readable_queryset`'s `refusing_unserved` opt-out (added for the UI in !38, unreleased) is removed: the UI no longer lists a type that does not serve GET, so every caller refuses. Follow-up `ui-unserved-list` is removed; the release notes say how the page answers.

## Constraints

- `scrud_django/ui/` reads and writes through the core; new decisions it needs from the core go there with a core test.
- CLAUDE.md test conventions; the `ui-unserved-list` test from !38 (`..._is_served_by_the_page`, which asserts the rows appear) flips to assert they do not, and its commit message says why.

## Approaches considered

- **A, driven by the type's `methods`:** hide rows only when `methods` leave out GET. Rejected: it fits only types nobody can read, which rules out the later analysis UI.
- **B1, driven by the requester (chosen):** hide rows whenever this requester may create but not list, whatever the reason. Submitters and analysts share one page and one type, and grants decide who sees rows.
- **B2, B1 plus a built-in create form:** deferred to #66, which needs its own design.

## Left to the builder

- The exact shape of the withheld marker on the page's data.
- How the page re-raises the request check's refusal after asking `allowed_methods_for`.
