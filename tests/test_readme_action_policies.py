"""The README's "Action policies" example policy is accepted as shown and
does what the README says: stored for the tests' checklist type in "org"
(its ``rbac_context`` and ``resource_type`` replaced), the filler's create
emails nobody, and their submit emails the assignee of ``awaiting`` the
subject and body the README quotes, the link under ``BASE_URL``."""

import json
import re
from pathlib import Path

import pytest
from django.core import mail
from safetydance_django.test import *  # noqa: F403, F401

from .fixtures import *  # noqa: F401, F403
from .fixtures import CHECKLIST
from .front_ends import api_url
from .steps import *  # noqa: F403, F401
from .test_action_notification import (  # noqa: F401
    BASE_URL,
    approver,
    checklists,
    created,
    filler,
    send,
    submit,
)

ROOT = Path(__file__).parent.parent


def _policy():
    readme = (ROOT / "README.md").read_text()
    start = readme.index("\n#### Action policies\n")
    section = readme[start : readme.index("\n### ", start + 1)]
    return json.loads(re.findall(r"```json\n(.*?)```", section, re.S)[0])


@pytest.mark.django_db
@test_context
def test_the_readme_policy_emails_the_assignee(front_end, checklists):
    policy = _policy()
    assert policy["rbac_context"] == "acme"
    policy.update(rbac_context="org", resource_type=CHECKLIST)
    f, a = filler(), approver()
    content, url, etag = created(front_end, checklists, f, a, policy=policy)
    assert send() == "Sent 1 action run.\n"
    assert mail.outbox == []

    Given.http.force_login(f)
    submit(content, url, etag)
    assert send() == "Sent 1 action run.\n"

    (sent,) = mail.outbox
    assert sent.to == [a.email]
    assert sent.subject == "Q4 release is waiting for you"
    pk = url.rstrip("/").rsplit("/", 1)[-1]
    path = api_url(
        front_end, "family-detail", kwargs={"type_slug": checklists.slug, "slug": pk}
    )
    assert sent.body == f"It is now in awaiting: {BASE_URL}{path}"
