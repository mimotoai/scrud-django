"""What the deprecated haystack adapter says about itself.

Kept apart from ``scrud_django.search`` so the system checks
(``scrud_django.W020``, the processor is set, and ``scrud_django.W021``, a
connection does not exclude the index) can name it without importing
haystack, which an app without the ``search`` extra does not have.
"""

REMOVED_IN = "0.24.0"

PROCESSOR_PATH = "scrud_django.search.OnCommitSignalProcessor"
INDEX_PATH = "scrud_django.search_indexes.ResourceIndex"


def deprecation_message(path: str) -> str:
    if path == INDEX_PATH:
        what = (
            "scrud never queries its index. haystack builds it whenever it "
            "loads its indexes (update_index, rebuild_index, a query, a signal "
            "processor handling a save). If you query resources through "
            "haystack, copy the adapter into your project first (README "
            '"Search (deprecated)"); otherwise exclude it with '
            '"EXCLUDED_INDEXES": ["scrud_django.search_indexes.ResourceIndex"] '
            "in each HAYSTACK_CONNECTIONS entry, or remove haystack if nothing "
            "else uses it"
        )
    else:
        what = (
            "scrud never queries its index. Remove HAYSTACK_SIGNAL_PROCESSOR, "
            "or point it at haystack's RealtimeSignalProcessor (or your own) "
            "if your own models need signal indexing, as scrud's processor "
            "indexes every model with an index; if you query resources "
            'through haystack, copy the adapter first (README "Search '
            '(deprecated)")'
        )
    return (
        f"{path} is deprecated and will be removed in scrud-django {REMOVED_IN}: "
        f"{what}; a database-backed SearchDocument is planned (scrud-django "
        "issue #67)."
    )
