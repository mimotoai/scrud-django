"""A governed model whose contexts come from a relation: a
``tests.ChecklistItem`` is in its checklist's ``rbac_context``
(``contexts_for``, as the README's own-model section documents a custom
one). `ITEM_WORKFLOW` is what a hand-written route writes it through
(``ModelWorkflow.write`` and ``.delete``)."""

from scrud_django.ninja import workflow_check

from .models import ChecklistItem

CHECKLIST_ITEM = "tests://ChecklistItem"


def item_state(item):
    """The content the item's workflow policies read."""
    return {"title": item.title, "state": item.state}


def item_contexts(item):
    """An item's contexts: its checklist's."""
    return [item.checklist.rbac_context]


ITEM_WORKFLOW = workflow_check(
    CHECKLIST_ITEM,
    model=ChecklistItem,
    state_of=item_state,
    contexts_for=item_contexts,
)
