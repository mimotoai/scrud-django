import re
from uuid import uuid4

from django.db import migrations
from django.utils import timezone

import scrud_django.models.fields

WORKFLOW_POLICY_TYPE_URI = "http://api.openteams.com/json-ld/WorkflowPolicy"
# Frozen here: a migration does not follow later changes of
# scrud_django.core.urns, whose grammar these are copies of
# (tests/test_policy_urns.py pins them alike).
MAX_URN_LENGTH = 255
WORKFLOW_URN_PATTERN = (
    r"urn:scrud:workflow:"
    r"(?:[A-Za-z0-9\-._~!$&'()*+,;=@/?]|%[0-9A-Fa-f]{2})+"
    r":"
    r"(?:[A-Za-z0-9\-._~!$&'()*+,;=@/?:]|%[0-9A-Fa-f]{2})+"
    r"\Z"
)
WORKFLOW_URN = re.compile(WORKFLOW_URN_PATTERN)


def is_workflow_urn(value):
    return (
        isinstance(value, str)
        and len(value) <= MAX_URN_LENGTH
        and WORKFLOW_URN.match(value) is not None
    )


def generated_workflow_urn():
    return f"urn:scrud:workflow:uuid:{uuid4()}"


def give_policies_urns(apps, schema_editor):
    """Give every stored ``WorkflowPolicy`` a URN, in its content and in the
    column: the one its content has, when it is a workflow URN no other
    policy has, else a generated one."""
    Resource = apps.get_model("scrud_django", "Resource")
    db = schema_editor.connection.alias
    taken = set()
    policies = Resource.objects.using(db).filter(
        resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI
    )
    for policy in policies.order_by("pk"):
        content = policy.content
        if not isinstance(content, dict):
            continue
        urn = content.get("urn")
        if not is_workflow_urn(urn) or urn in taken:
            urn = generated_workflow_urn()
        taken.add(urn)
        Resource.objects.using(db).filter(pk=policy.pk).update(
            content={**content, "urn": urn},
            urn=urn,
            etag=uuid4().hex,
            modified_at=timezone.now(),
        )


def clear_urns(apps, schema_editor):
    Resource = apps.get_model("scrud_django", "Resource")
    Resource.objects.using(schema_editor.connection.alias).update(urn=None)


class Migration(migrations.Migration):
    dependencies = [
        ('scrud_django', '0010_resource_base_manager'),
    ]

    operations = [
        migrations.AddField(
            model_name='resource',
            name='urn',
            field=scrud_django.models.fields.UrnField(
                editable=False, max_length=255, null=True, unique=True
            ),
        ),
        migrations.RunPython(give_policies_urns, clear_urns),
    ]
