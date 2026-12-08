"""Each test process indexes into a search store of its own.

Two pytest runs from one checkout (a forward and a ``--reverse`` run, the
database suites in containers sharing a bind-mounted checkout, or a test that
starts a pytest of its own) must not contend for one on-disk Whoosh index:
haystack's Whoosh backend writes through ``AsyncWriter``, which retries a
held lock forever, so the loser hangs (follow-up
``parallel-runs-share-whoosh-index``).
"""

import subprocess
import sys
import textwrap
from pathlib import Path

from haystack import connections

CHILD = textwrap.dedent(
    """
    from django.conf import settings

    from tests.settings import SETTINGS

    settings.configure(**SETTINGS)

    import django

    django.setup()

    from haystack import connections

    backend = connections["default"].get_backend()
    backend.setup()
    backend.index.writer().cancel()  # whoosh.index.LockError if it is held
    print("indexed")
    """
)


def test_another_process_writes_its_index_while_this_one_holds_the_lock():
    backend = connections["default"].get_backend()
    backend.setup()
    writer = backend.index.writer()  # holds this process's write lock
    try:
        result = subprocess.run(
            [sys.executable, "-c", CHILD],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        writer.cancel()

    assert result.returncode == 0, result.stdout + result.stderr
    assert "indexed" in result.stdout
