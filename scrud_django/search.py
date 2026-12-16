"""haystack integration (the ``search`` extra). DEPRECATED in 0.22.0, removed
in 0.23.0.

The adapter writes to an outside index after the commit, and scrud never
queries that index. Search returns as a database-backed SearchDocument
(planned, scrud-django issue #67).

To keep using it until 0.23.0, set
``HAYSTACK_SIGNAL_PROCESSOR = "scrud_django.search.OnCommitSignalProcessor"``.
`OnCommitSignalProcessor` updates the search index when a write commits, so a
write rolled back (a post-save 403, any error) leaves the index as it was.
"""

import warnings

from django.db import models, transaction
from haystack.exceptions import NotHandled
from haystack.signals import BaseSignalProcessor
from haystack.utils import get_identifier

from scrud_django.search_deprecation import PROCESSOR_PATH, deprecation_message

_WARNED: set[str] = set()


def warn_deprecated(path: str, stacklevel: int = 2) -> None:
    """Warn that `path` is deprecated, the first time in a process. `stacklevel`
    counts as ``warnings.warn``'s does from the caller of this function: 1 is
    the function calling `warn_deprecated`, 2 its caller. A warning turned into
    an error is raised again on the next use."""
    if path in _WARNED:
        return
    warnings.warn(
        deprecation_message(path), DeprecationWarning, stacklevel=stacklevel + 1
    )
    _WARNED.add(path)


class OnCommitSignalProcessor(BaseSignalProcessor):
    """haystack's ``RealtimeSignalProcessor``, deferred: a saved or deleted
    instance of an indexed model is updated in, or removed from, the index
    once its write commits (``transaction.on_commit`` on the database of the
    save), or at once outside a transaction. A deleted instance is named
    (``get_identifier``) when the delete happens, while it still has its pk.
    An index error never fails the write (``robust``): Django logs it on the
    ``django.db.backends.base`` logger."""

    def setup(self):
        # stacklevel=3 names the line that constructs the processor (haystack's
        # ready() for a configured app).
        warn_deprecated(PROCESSOR_PATH, stacklevel=3)
        models.signals.post_save.connect(self.enqueue_save)
        models.signals.post_delete.connect(self.enqueue_delete)

    def teardown(self):
        models.signals.post_save.disconnect(self.enqueue_save)
        models.signals.post_delete.disconnect(self.enqueue_delete)

    def indexes_for(self, sender, instance):
        """``(backend alias, index)`` of each search backend that indexes
        `sender`."""
        found = []
        for using in self.connection_router.for_write(instance=instance):
            try:
                index = self.connections[using].get_unified_index().get_index(sender)
            except NotHandled:
                continue
            found.append((using, index))
        return found

    def enqueue_save(self, sender, instance, using=None, **kwargs):
        if not self.indexes_for(sender, instance):
            return

        def update():
            for backend, index in self.indexes_for(sender, instance):
                index.update_object(instance, using=backend)

        transaction.on_commit(update, using=using, robust=True)

    def enqueue_delete(self, sender, instance, using=None, **kwargs):
        if not self.indexes_for(sender, instance):
            return
        identifier = get_identifier(instance)

        def remove():
            for backend, index in self.indexes_for(sender, instance):
                index.remove_object(identifier, using=backend)

        transaction.on_commit(remove, using=using, robust=True)
