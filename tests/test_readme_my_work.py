"""The README's "What a user may do now, and my work" example runs as shown,
and says what it does: the assignee's `submit` is yes, and the queryset walk
yields the assignee's checklist."""

import re
from pathlib import Path

import pytest
from django.test import RequestFactory

from .test_my_work import (  # noqa: F401
    CHECKLIST,
    CHECKLIST_SLUG,
    families,
    flow_type,
    participant,
    store,
)

ROOT = Path(__file__).parent.parent


def _example():
    readme = (ROOT / "README.md").read_text()
    start = readme.index("\n#### What a user may do now, and my work\n")
    section = readme[start : readme.index("\n### ", start + 1)]
    return re.findall(r"```python\n(.*?)```", section, re.S)[0]


@pytest.mark.django_db
def test_the_readme_moves_example_runs(front_end, capsys):
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    user = participant(CHECKLIST)
    checklist = store(row, user)
    namespace = {
        "user": user,
        "checklist": checklist,
        "request": RequestFactory().get("/"),
    }

    exec(_example(), namespace)

    assert [(m.name, m.answer.value) for m in namespace["moves"].exits] == [
        ("submit", "yes")
    ]
    assert namespace["moves"].states == ("filling",)
    assert capsys.readouterr().out == f"{checklist.pk} ['submit']\n"
