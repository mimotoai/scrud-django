"""What the deprecated haystack adapter says about itself.

Kept apart from ``scrud_django.search`` so the system check
(``scrud_django.W020``) can name it without importing haystack, which an app
without the ``search`` extra does not have.
"""

DEPRECATED_IN = "0.22.0"
REMOVED_IN = "0.23.0"

PROCESSOR_PATH = "scrud_django.search.OnCommitSignalProcessor"
INDEX_PATH = "scrud_django.search_indexes.ResourceIndex"


def deprecation_message(path: str) -> str:
    return (
        f"{path} is deprecated and will be removed in scrud-django {REMOVED_IN}: "
        "scrud never queries its index. Remove HAYSTACK_SIGNAL_PROCESSOR unless "
        "you query the haystack index yourself; a database-backed SearchDocument "
        "is planned (scrud-django issue #67)."
    )
