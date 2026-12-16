# Deprecate the haystack adapter; take Whoosh out of the test run — Implementation Plan

> Superseded where it differs by the spec's "As built" note.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** scrud's own test run writes no search index, and the haystack adapter warns that it is deprecated, while it keeps working unchanged for adopters (#71).

**Architecture:** The test settings stop configuring a signal processor and point haystack at its `SimpleEngine`. The adapter's on-commit tests connect `OnCommitSignalProcessor` themselves through one shared fixture. The adapter then gets a once-per-process `DeprecationWarning`. The docs say what is deprecated and what to do.

**Tech Stack:** Django, django-haystack 3.x (`SimpleEngine`, `BaseSignalProcessor`), pytest, pytest-django.

**Spec:** `docs/superpowers/specs/2026-12-14-haystack-deprecation-design.md`

## Global Constraints

- Every commit subject ends with `(#71)`. Every commit message ends with the line `Claude-Session: https://claude.ai/code/session_01SAZeWtHQURSMBSQ2JoHj9e`.
- The adapter's behaviour for an app that configures it does not change. The only addition is the warning.
- The `search` extra in `pyproject.toml` (`django-haystack>=3.3`, `whoosh-reloaded>=2.7.5`) stays as it is. The dev group keeps `scrud-django[search,ui,drf]`.
- `pyproject.toml`'s `filterwarnings = ["error:scrud_django:DeprecationWarning"]` stays. A deprecation warning whose message starts with `scrud_django` is an error in scrud's tests unless a test expects or suppresses it.
- Test conventions are in `CLAUDE.md`: `@pytest.mark.django_db` first and `@test_context` directly above the function; tests pass in any order and alone (`--reverse` too); receivers are connected per test and disconnected after.
- Code must work on SQLite, PostgreSQL, MySQL and MariaDB.
- Don't push, open an MR, merge or release without asking the owner.

## Review Focus

1. **An adopter who still sets `HAYSTACK_SIGNAL_PROCESSOR = "scrud_django.search.OnCommitSignalProcessor"` keeps indexing on commit exactly as before.** Pinned by `tests/test_post_commit.py`'s update and remove assertions, which keep running through the shared fixture (Task 1).
2. **An app with haystack installed and no processor configured gets no scrud deprecation warning from saving or deleting resources.** It never builds the index. Pinned by `test_a_resource_written_with_the_test_settings_indexes_nothing` (Task 1), extended in Task 2 to record warnings.
3. **The warning fires once per process for each path, not on every save.** A long-running server must not log it per request. Pinned by `test_each_path_warns_once_a_process` (Task 2).
4. **The warning's message starts with the deprecated path**, so `-W error::DeprecationWarning` filters on `scrud_django` match it, as for the DRF aliases. Pinned by the `match=r"^scrud_django\.search..."` patterns (Task 2).
5. **No test leaves a processor connected for later tests**, which would make the suite depend on order. Pinned by the fixture's `teardown()` and by the suite passing with `--reverse` (Task 4).

---

### Task 1: Take Whoosh out of the test run

**Files:**
- Modify: `tests/settings.py` (lines ~25-34: `WHOOSH_INDEX`, its `tempfile`/`atexit`/`shutil` imports if no longer used; ~145-161: `HAYSTACK_CONNECTIONS`, `HAYSTACK_SIGNAL_PROCESSOR` and their comment)
- Modify: `tests/conftest.py` (add the `indexed` fixture)
- Modify: `tests/test_post_commit.py` (module docstring lines 1-6; delete its own `indexed` fixture, lines ~102-115, and the now-unused `ResourceIndex` import)
- Modify: `tests/test_atomic_writes.py` (`test_what_runs_on_a_writes_commit_reads_no_type_through_the_read_router`, ~line 284: take the `indexed` fixture)
- Delete: `tests/test_search_index_isolation.py`
- Create: `tests/test_search_deprecation.py`

**Interfaces:**
- Produces: the pytest fixture `indexed` in `tests/conftest.py`, yielding `list[tuple[str, object]]`. Entries are `("update", pk)` for each `Resource` the index updates and `("remove", identifier)` for each removal (identifier as `haystack.utils.get_identifier` gives it, e.g. `"scrud_django.resource.7"`). This is the same format as the fixture it replaces. While the test runs, an `OnCommitSignalProcessor` is connected, and `teardown()` runs after the test. `ResourceIndex.update_object` is stubbed to record the call and run `self.full_prepare(instance)`, as a real engine's update does, so `prepare`'s reads happen on commit. `ResourceIndex.remove_object` is stubbed to record the call.

- [ ] **Step 1: Write the failing tests** in `tests/test_search_deprecation.py`

```python
def test_the_test_settings_configure_no_index_on_disk():
    from django.conf import settings
    from tests import settings as test_settings

    assert not hasattr(settings, "HAYSTACK_SIGNAL_PROCESSOR")
    assert settings.HAYSTACK_CONNECTIONS["default"]["ENGINE"] == (
        "haystack.backends.simple_backend.SimpleEngine"
    )
    assert not hasattr(test_settings, "WHOOSH_INDEX")
    assert type(apps.get_app_config("haystack").signal_processor) is BaseSignalProcessor


@pytest.mark.django_db
def test_a_resource_written_with_the_test_settings_indexes_nothing(
    monkeypatch, django_capture_on_commit_callbacks
):
    # Record every call to SimpleSearchBackend.update/remove (monkeypatch).
    # Create a resource through ResourceRegistration.register (a type the
    # suite registers, e.g. partner-profiles with partner_profile_post_data
    # or a todo), then delete it, each inside
    # django_capture_on_commit_callbacks(execute=True).
    assert calls == []
```

`apps` is `django.apps.apps` and `BaseSignalProcessor` is `haystack.signals.BaseSignalProcessor`. Reuse the suite's existing helpers for creating a resource; don't add new ones.

- [ ] **Step 2: Run them to check they fail**

Run: `uv run pytest tests/test_search_deprecation.py -q`
Expected: `test_the_test_settings_configure_no_index_on_disk` FAILS (the processor and Whoosh are still set). The second test may already pass (Whoosh's backend is not `SimpleSearchBackend`). Note which.

- [ ] **Step 3: Change `tests/settings.py`**

Remove `WHOOSH_INDEX`, its `mkdtemp`/`atexit` lines and their comment, and `HAYSTACK_SIGNAL_PROCESSOR`. Set `HAYSTACK_CONNECTIONS = {"default": {"ENGINE": "haystack.backends.simple_backend.SimpleEngine"}}`. Replace the comment with one line saying no processor is set, so the test run indexes nothing (the adapter's tests connect it: `tests/conftest.py`'s `indexed`). Keep `"haystack"` in `INSTALLED_APPS`.

- [ ] **Step 4: Add the `indexed` fixture to `tests/conftest.py`** as described under Interfaces, built from haystack's `connections` and `connection_router` (`from haystack import connection_router, connections`). Monkeypatch the two `ResourceIndex` methods with the `monkeypatch` fixture. Call `processor.teardown()` after the yield.

- [ ] **Step 5: Point the adapter tests at it**

In `tests/test_post_commit.py`, delete the local `indexed` fixture and the `ResourceIndex` import. Change the docstring's "the test settings' `HAYSTACK_SIGNAL_PROCESSOR`" to "connected by the `indexed` fixture". In `tests/test_atomic_writes.py`, add `indexed` to the parameters of `test_what_runs_on_a_writes_commit_reads_no_type_through_the_read_router`. Keep its `recorded_indexing()` and its assertions unchanged. Delete `tests/test_search_index_isolation.py`.

- [ ] **Step 6: Run the affected tests and the suite**

Run: `uv run pytest tests/test_search_deprecation.py tests/test_post_commit.py tests/test_atomic_writes.py tests/test_conditional.py -q`
Expected: all pass.
Run: `uv run pytest -q`
Expected: all pass, with no `scrud-whoosh-*` directory created under the system temporary directory (`ls "${TMPDIR:-/tmp}" | grep scrud-whoosh` prints nothing new).

- [ ] **Step 7: Lint and commit**

Run: `uv run ruff check .` and `uv run ruff format --check .` (fix only the touched files).

```bash
git add tests/settings.py tests/conftest.py tests/test_post_commit.py tests/test_atomic_writes.py tests/test_search_deprecation.py
git rm tests/test_search_index_isolation.py
git commit -m "test: index nothing in the test run; the adapter's tests connect its processor (#71)"
```

---

### Task 2: The adapter warns that it is deprecated

**Files:**
- Modify: `scrud_django/search.py` (module docstring; `OnCommitSignalProcessor.setup`; new helper)
- Modify: `scrud_django/search_indexes.py` (`ResourceIndex.__init__`)
- Modify: `tests/conftest.py` (`indexed`: suppress the warning while it connects the processor and builds the index)
- Modify: `tests/test_conditional.py` (`test_last_modified_agrees_with_envelope_when_use_tz_is_false`, the `ResourceIndex()` line ~409)
- Test: `tests/test_search_deprecation.py`

**Interfaces:**
- Consumes: the `indexed` fixture (Task 1).
- Produces, in `scrud_django/search.py`:
  - `_WARNED: set[str]`, the paths already warned in this process;
  - `warn_deprecated(path: str) -> None`, which warns `DeprecationWarning` with `deprecation_message(path)` the first time it is called for `path` in a process and does nothing after that;
  - `deprecation_message(path: str) -> str`, which returns exactly:
    `f"{path} is deprecated (kept for one release): scrud-django's search returns as a database-backed SearchDocument (scrud-django issue #67). Remove HAYSTACK_SIGNAL_PROCESSOR unless you query the haystack index yourself."`
  - The two paths: `"scrud_django.search.OnCommitSignalProcessor"` (warned in `setup()`) and `"scrud_django.search_indexes.ResourceIndex"` (warned in `ResourceIndex.__init__`, which calls `super().__init__()`; haystack builds it when it builds the unified index, not on import).

- [ ] **Step 1: Write the failing tests** in `tests/test_search_deprecation.py`

```python
PROCESSOR = r"^scrud_django\.search\.OnCommitSignalProcessor is deprecated"
INDEX = r"^scrud_django\.search_indexes\.ResourceIndex is deprecated"


def test_setting_up_the_processor_warns(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match=PROCESSOR):
        processor = OnCommitSignalProcessor(connections, connection_router)
    processor.teardown()


def test_building_the_index_warns(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match=INDEX):
        ResourceIndex()


def test_each_path_warns_once_a_process(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning):
        ResourceIndex()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ResourceIndex()
    assert caught == []


def test_the_message_says_what_replaces_it_and_what_to_do():
    message = search.deprecation_message("scrud_django.search.OnCommitSignalProcessor")
    assert "kept for one release" in message
    assert "SearchDocument" in message
    assert "HAYSTACK_SIGNAL_PROCESSOR" in message
```

Also extend `test_a_resource_written_with_the_test_settings_indexes_nothing` (Task 1). Reset `_WARNED` with monkeypatch, record warnings around the writes (`warnings.catch_warnings(record=True)`, `simplefilter("always")`), and assert no recorded warning message starts with `scrud_django.search`.

- [ ] **Step 2: Run them to check they fail**

Run: `uv run pytest tests/test_search_deprecation.py -q`
Expected: the new tests FAIL (`search` has no `_WARNED`, or no warning was raised).

- [ ] **Step 3: Implement `warn_deprecated` and `deprecation_message`** in `scrud_django/search.py`, and call them from `OnCommitSignalProcessor.setup()` and `ResourceIndex.__init__`. Use `warnings.warn(..., DeprecationWarning, stacklevel=...)` with a stacklevel that names the line that constructed the object. The module docstring opens by saying the module is deprecated, kept for one release, and why (it writes after the commit into an outside index; scrud never queries it).

- [ ] **Step 4: Keep the adapter tests quiet**

In `tests/conftest.py`'s `indexed`, construct the processor and build the unified index (`connections["default"].get_unified_index().get_index(Resource)`) inside `warnings.catch_warnings()` with `warnings.filterwarnings("ignore", message=r"scrud_django\.search", category=DeprecationWarning)`. A test that saves first then never meets the warning, in any order. In `tests/test_conditional.py`, wrap the `ResourceIndex().prepare(resource)` line the same way.

- [ ] **Step 5: Run the tests and the suite**

Run: `uv run pytest tests/test_search_deprecation.py tests/test_post_commit.py tests/test_atomic_writes.py tests/test_conditional.py -q`
Expected: all pass.
Run: `uv run pytest -q` and `uv run pytest -q --reverse`
Expected: all pass.

- [ ] **Step 6: Lint and commit**

```bash
git add scrud_django/search.py scrud_django/search_indexes.py tests/conftest.py tests/test_conditional.py tests/test_search_deprecation.py
git commit -m "feat(search): deprecate the haystack adapter, warning once a process (#71)"
```

---

### Task 3: Docs

**Files:**
- Modify: `README.md` (install note ~lines 25-29; "### Search (optional)" ~lines 2660-2678)
- Modify: `docs/installation.md` (~lines 26-29, the same install note)
- Modify: `docs/release-notes.md` (Unreleased: a new `### Deprecated` section after `### Changed`)
- Modify: `docs/follow-ups.md` (`parallel-runs-share-whoosh-index`, ~line 4284: the "Fixed:" paragraph)

- [ ] **Step 1: Install notes.** In both files, replace "For haystack search support, install the `search` extra:" with a note that the `search` extra (haystack) is deprecated and kept for one release, followed by the same command and a link to the README's search section.

- [ ] **Step 2: README "Search (optional)".** Retitle it "Search (deprecated)". Open with: the haystack adapter is deprecated and kept for one release. scrud never queries its index, and the index is written after the commit into a store outside the database, so a save can wait on its lock and the index can drift. Remove `HAYSTACK_SIGNAL_PROCESSOR` unless you query the index yourself. Search returns as a database-backed `SearchDocument`, written in the write's transaction. Keep the existing configuration example and the `OnCommitSignalProcessor` paragraph below that, for apps still using it.

- [ ] **Step 3: Release notes.** Add to Unreleased:

```markdown
### Deprecated

* **The haystack adapter** (`scrud_django.search`, `scrud_django.search_indexes`,
  the `search` extra) is kept for one more release and then removed. Using it
  warns (`DeprecationWarning`, once a process). scrud never queries its index:
  unless you query it yourself, remove `HAYSTACK_SIGNAL_PROCESSOR` (haystack
  then indexes nothing). Search returns as a database-backed `SearchDocument`
  written in the write's transaction (#67). scrud's own test run no longer
  writes a search index (#71).
```

- [ ] **Step 4: Follow-up.** In `parallel-runs-share-whoosh-index`, replace the "Fixed:" paragraph's first sentence with: "Fixed (#71): the test settings configure no signal processor and use haystack's `SimpleEngine`, so no test writes an index on disk; the adapter's tests connect `OnCommitSignalProcessor` themselves (`tests/conftest.py`'s `indexed`). `tests/test_search_index_isolation.py` is gone." Keep the paragraph's history of the hang.

- [ ] **Step 5: Build the docs and commit**

Run: `uv run --group docs sphinx-build -W -b html docs docs/_build`
Expected: build succeeded, no warnings.

```bash
git add README.md docs/installation.md docs/release-notes.md docs/follow-ups.md
git commit -m "docs: the haystack adapter is deprecated; what to do and what replaces it (#71)"
```

---

### Task 4: Verify on every database

No code changes. Re-run anything that fails after fixing it in the task that owns it.

- [ ] **Step 1: Local checks**

Run each, and expect each to pass:
`uv run pytest -q`, `uv run pytest -q --reverse`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run python manage.py check`, `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run`.

- [ ] **Step 2: PostgreSQL, MySQL and MariaDB**

Use the Docker-network runner, with one container per database. Mount the worktree read-only at `/src` and copy it into each container's own `/work` (excluding `.venv`, `.superpowers` and `node_modules`), as CI's `test-postgres` and `test-mysql` jobs do. Wrap pytest in `timeout 7200`. MariaDB runs in CI's image (`ghcr.io/astral-sh/uv:0.9-python3.13-bookworm-slim` plus `build-essential default-libmysqlclient-dev pkg-config`). Don't run a local suite against the worktree at the same time. Expected: each suite passes. Remove the containers and network afterwards.

- [ ] **Step 3: Record the results** (pass counts per database) for the merge request description. Push nothing.
