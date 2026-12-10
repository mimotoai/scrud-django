"""What ``my-work/mine/`` costs (#61, spec §3): one family of N instances
across three types, the README's Participant grants, one in ten assigned to
the requester. Skipped unless ``--run-bench``; it prints the rows per
second (the figures are recorded in follow-up ``my-work-cost``) and asserts
only that my work answers and is complete."""

import datetime
import time

import pytest

from scrud_django.models import Resource

from .fixtures import store_defined_type  # noqa: F401
from .test_my_work import (  # noqa: F401
    CHECKLIST,
    PREFIX,
    families,
    flow_type,
    iri_of,
    logged_in,
    my_work,
    participant,
)

T0 = datetime.datetime(2026, 12, 1, 9, 0, tzinfo=datetime.UTC)
TYPES = [
    (PREFIX + name, f"bench-{name.lower()}s") for name in ("Alpha", "Beta", "Gamma")
]


@pytest.mark.bench
@pytest.mark.django_db
@pytest.mark.parametrize("rows", [1000, 10000])
def test_my_work_cost(front_end, settings, rows):
    settings.SCRUD_MY_WORK_MAX_ROWS = rows
    types = [flow_type(uri, slug) for uri, slug in TYPES]
    me = participant(*(uri for uri, _ in TYPES))
    mine, other = iri_of(me), "https://bench.test/users/someone"
    # Through `save()`, which writes each resource's `ResourceContext` rows
    # (`bulk_create()` writes none), as the API stores them.
    for n in range(rows):
        Resource.objects.create(
            resource_type=types[n % 3],
            content={
                "rbac_context": "org",
                "state": "filling",
                "assignees": {"filling": mine if n % 10 == 0 else other},
            },
            etag=f"bench-{n}",
            modified_at=T0 + datetime.timedelta(seconds=n),
        )
    client = logged_in(me)

    started = time.perf_counter()
    answer = my_work(client, front_end)
    elapsed = time.perf_counter() - started

    print(
        f"\nmy-work/mine/ ({front_end}): {rows} rows, {len(answer['items'])} "
        f"listed, {elapsed:.2f} s, {rows / elapsed:.0f} rows/s"
    )
    assert answer["complete"] is True
