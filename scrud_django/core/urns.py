"""URNs of workflow policies: ``urn:scrud:workflow:<authority>:<name>``.

A ``WorkflowPolicy`` carries its URN in its content (``urn``), which
`scrud_django.models.Resource.save` mirrors into the unique ``Resource.urn``
column. The prefix is compared exactly (lowercase); the authority has no
``:`` and is chosen freely, the name is the rest. Both are non-empty and use
only the characters of RFC 8141's NSS (and no ``:`` in the authority). Without
one a created policy gets ``urn:scrud:workflow:uuid:<uuid4>``.
"""

import re
from collections.abc import Mapping
from uuid import uuid4

from scrud_django.exceptions import WorkflowPolicyInvalidError

WORKFLOW_URN_PREFIX = "urn:scrud:workflow:"

# RFC 8141 NSS characters (pchar, "/" and "?"): letters, digits, the
# unreserved and sub-delimiter marks, "@", "/", "?" and percent-escapes.
_NSS = r"(?:[A-Za-z0-9\-._~!$&'()*+,;=@/?]|%[0-9A-Fa-f]{2})+"
_AUTHORITY = r"(?:[A-Za-z0-9\-._~!$&'()*+,;=@/?]|%[0-9A-Fa-f]{2})+"
_WORKFLOW_URN = re.compile(
    re.escape(WORKFLOW_URN_PREFIX) + "(" + _AUTHORITY + "):(" + _NSS + r")\Z"
)


def is_workflow_urn(value: object) -> bool:
    """Whether `value` is a string of the form of a workflow URN (syntax
    only: nothing says it names a policy)."""
    return isinstance(value, str) and _WORKFLOW_URN.match(value) is not None


def generated_workflow_urn() -> str:
    """A new URN for a policy whose writer named none."""
    return f"{WORKFLOW_URN_PREFIX}uuid:{uuid4()}"


def check_policy_urn(body: Mapping, stored: Mapping | None) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, 400) a ``WorkflowPolicy`` write
    `body` whose ``urn`` is not a workflow URN, or, replacing the stored
    content `stored` (``None`` for a create), one that changes the URN the
    policy has. A write that omits ``urn`` keeps it (`Resource.save`
    carries the stored one into the content), so that every PUT that works
    without URNs works unchanged."""
    if "urn" in body and not is_workflow_urn(body["urn"]):
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy's urn must have the form "
            f"'{WORKFLOW_URN_PREFIX}<authority>:<name>', not {body['urn']!r}."
        )
    if stored is None:
        return
    kept = stored.get("urn")
    if isinstance(kept, str) and "urn" in body and body["urn"] != kept:
        raise WorkflowPolicyInvalidError(
            f"A WorkflowPolicy's urn ({kept!r}) cannot be changed."
        )
