# Deprecate the haystack adapter; take Whoosh out of the test run — design

#71. A small change, split out of #67 (search phase 1). Search itself is deferred:
#67 keeps the scrud-owned `SearchDocument`, picked up when the checklist app
needs search.

## Intent

haystack writes scrud's search index after the commit, into an index outside
the database. With `OnCommitSignalProcessor` and Whoosh that can hang a save
(the `AsyncWriter` lock), lose a delete (`LockError` on remove) and let the
index drift from the database; it hung the database test suites for 15 hours.
Nothing in scrud queries that index. Fix the breakage now, without building
search: stop scrud's own tests writing an index, and deprecate the adapter so
adopters learn it goes and what replaces it.

haystack indexes nothing unless an app sets `HAYSTACK_SIGNAL_PROCESSOR` (its
default, `haystack.signals.BaseSignalProcessor`, connects no signal). Only an
app that opted into scrud's processor (or haystack's realtime one) is exposed.

## Goals

- scrud's own test run writes no search index, so nothing in it can wait on a
  Whoosh lock; the per-process `WHOOSH_INDEX` workaround goes.
- The adapter (`scrud_django.search`, `scrud_django.search_indexes`, the
  `search` extra) keeps working unchanged for one more minor release, and warns.
- Adopters are told plainly: remove `HAYSTACK_SIGNAL_PROCESSOR` unless you
  query the index yourself; search returns as a database-backed
  `SearchDocument` (#67).

## Non-goals

- Any search feature (`SearchDocument`, `core.search`, a query parameter):
  #67 and #68.
- Fixing the adapter's own bugs (e.g. `ResourceIndex.apply` raising
  `TypeError` on a non-string match). It is deprecated; it changes only by
  warning.
- Removing haystack. That is the release after the next one.

## Anti-goals

- An app that uses the `search` extra breaks on upgrade.
- The adapter's on-commit behaviour loses its tests while it is still
  shipped.
- Any scrud test, in any run, still writes an on-disk index.

## Approaches

- **A. Deprecate and take it out of the test run (chosen, owner).** Small;
  keeps adopters working with a warning; ends the test hangs.
- B. Remove haystack outright. Cleanest, but breaks `search` extra users with
  no warning release.
- C. A bounded-wait Whoosh engine. Rejected in #67 as a stopgap; keeps the
  after-commit drift.

## Design

**Warning.** A `DeprecationWarning` when the adapter is used: when
`OnCommitSignalProcessor` is set up, and when haystack builds `ResourceIndex`
(an app indexing resources with a processor of its own). Its message starts
with the module path (`scrud_django.search ...`), as the DRF aliases'
warnings do (`scrud_django/_aliases.py`), says it is kept for one release, and
names the replacement (#67). Once a process, per path.

**Test settings** (`tests/settings.py`):
- no `HAYSTACK_SIGNAL_PROCESSOR`;
- `HAYSTACK_CONNECTIONS` uses haystack's `SimpleEngine` (no files, no lock);
- `WHOOSH_INDEX`, its `mkdtemp`/`atexit` and the comment about the lock go;
- `"haystack"` stays in `INSTALLED_APPS`, and the dev dependency keeps the
  `search` extra, so the adapter's tests still import it.

**Adapter tests.** The tests that check indexing on commit
(`tests/test_post_commit.py`'s `indexed` assertions,
`tests/test_atomic_writes.py`'s `recorded_indexing` test,
`tests/test_conditional.py`'s `ResourceIndex` use) connect
`OnCommitSignalProcessor` themselves through a fixture (`setup()`, and
`teardown()` after), with the index's writes stubbed, and expect the
deprecation warning (the pytest config turns `scrud_django` deprecation
warnings into errors). The rest of the suite runs with no processor.

**Removed.** `tests/test_search_index_isolation.py`: no test writes an index,
so two processes cannot contend for one. The follow-up
`parallel-runs-share-whoosh-index` in `docs/follow-ups.md` is marked resolved
by this change.

**Docs.**
- README install note (~25) and "Search (optional)" (~2660): deprecated, kept
  for one release; remove `HAYSTACK_SIGNAL_PROCESSOR` unless you query the
  index; search returns as `SearchDocument` (#67).
- `docs/release-notes.md`, Unreleased, a "Deprecated" entry saying the same,
  and that scrud's own tests no longer index.

As built, the message names the versions (deprecated in 0.22.0, removed in
0.23.0) instead of "kept for one release", and there are two system checks:
`scrud_django.W020` (the processor is set) and `scrud_django.W021` (`haystack`
is installed and a connection does not exclude `ResourceIndex`), because
Python's default filters hide a `DeprecationWarning` that haystack's code
raises. The messages live in `scrud_django/search_deprecation.py`, split out
of `scrud_django.search` so the checks import no haystack. `warn_deprecated`
takes a `stacklevel` that points the warning at the line that constructs the
processor or index. The adapter's tests suppress the warning; only
`tests/test_search_deprecation.py` expects it. The docs also cover the exit
steps, including `EXCLUDED_INDEXES` (removing the processor alone leaves
`update_index` indexing resources, and a copied adapter needs it to avoid
haystack's duplicate-index `ImproperlyConfigured`), and
`docs/installation.md`.

This also supersedes the Intent lines above ("haystack indexes nothing unless
an app sets `HAYSTACK_SIGNAL_PROCESSOR`"): haystack builds `ResourceIndex`
whenever it loads its indexes, whatever the processor, which is why W021
exists. And it supersedes the adapter-tests lines above ("connect
`OnCommitSignalProcessor` themselves ... expect the deprecation warning"):
those tests suppress the warning (`ignoring_search_deprecation`) and only
`tests/test_search_deprecation.py` expects it.

## Left to the builder

- Exactly where the `ResourceIndex` warning fires (its `__init__` or haystack's
  index loading), provided it fires once and only when the index is built.
- Whether the adapter tests stub `update_object`/`remove_object` or the
  backend; `SimpleEngine`'s `update` warns "not implemented", which a stub
  avoids.

## Done when

- The full suite passes on SQLite, PostgreSQL, MySQL and MariaDB with no
  index directory created (a test may assert no `scrud-whoosh-*` directory
  appears).
- The adapter's on-commit tests still pass, and expect the warning.
- README and release notes say what is deprecated, what to do, and what
  replaces it.
