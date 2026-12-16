"""What the deprecated haystack adapter says about itself.

Kept apart from ``scrud_django.search`` so the system check
(``scrud_django.W020``) can name it without importing haystack, which an app
without the ``search`` extra does not have.
"""

REMOVED_IN = "0.23.0"

PROCESSOR_PATH = "scrud_django.search.OnCommitSignalProcessor"
INDEX_PATH = "scrud_django.search_indexes.ResourceIndex"


def deprecation_message(path: str) -> str:
    if path == INDEX_PATH:
        what = (
            "scrud never queries its index. haystack builds it for any project "
            "with haystack and scrud_django installed; exclude it with "
            '"EXCLUDED_INDEXES": ["scrud_django.search_indexes.ResourceIndex"] '
            "in each HAYSTACK_CONNECTIONS entry, or remove haystack if nothing "
            "else uses it"
        )
    else:
        what = (
            "scrud never queries its index. Remove HAYSTACK_SIGNAL_PROCESSOR "
            "unless you query the haystack index yourself"
        )
    return (
        f"{path} is deprecated and will be removed in scrud-django {REMOVED_IN}: "
        f"{what}; a database-backed SearchDocument is planned (scrud-django "
        "issue #67)."
    )
