"""``ModelWorkflow.write`` and ``.delete``, the entry point of a
hand-written route writing a governed model (`tests.versioned_urls`' ``V0``
workflow of ``tests.Post``), authorize the row as stored, read again and
locked in the write's transaction, never the instance the route passes: a
route that edits the instance first, or passes a stale one, acts on a row
only where the user may write it, as scrud's own-model routes
(``scoped_rbac.ninja.rbac_load``) decide it."""

import pytest
from scoped_rbac import access

from scrud_django.core import transitions
from scrud_django.core.versions import serving_as
from scrud_django.exceptions import (
    HiddenWorkflowTransitionError,
    WorkflowTransitionError,
)
from scrud_django.workflow import WORKFLOW_POLICY_TYPE_URI

from .fixtures import assign_role, user_with
from .models import Post
from .versioned import POST
from .versioned_fixtures import (  # noqa: F401 (fixtures)
    READ,
    VERSIONED,
    _request,
    _updater,
    _v0_workflow,
    post_policy,
    received,
    served,
)


def _stored(title, context, state="draft"):
    """A post stored in `context`, saved as the toolkit saves it."""
    with transitions.checked_save(Post):
        return Post.objects.create(title=title, state=state, rbac_context=context)


def _moved(post, context):
    """`post`'s row moved to `context` behind the caller's back (another
    request's write), its instance left as it was."""
    with transitions.checked_save(Post):
        Post.objects.filter(pk=post.pk).update(rbac_context=context)


def _row(post):
    return Post.objects.filter(pk=post.pk).values("title", "state", "rbac_context")


#: Whether the user may read posts in "b" too: the refusal of a write to a
#: row there is then 403 (``AccessDenied``), else 404 (``ObjectNotFound``),
#: as an own-model route's ``rbac_load`` answers.
READS_B = pytest.mark.parametrize(
    "reads_b, refused",
    [(False, access.ObjectNotFound), (True, access.AccessDenied)],
    ids=["unreadable", "readable"],
)

#: The values of the write: the title only (the row keeps its context), and
#: the title with a move to "a" (where the user may write).
VALUES = pytest.mark.parametrize(
    "values",
    [{"title": "edited"}, {"title": "edited", "rbac_context": "a"}],
    ids=["title", "moving-to-a"],
)


def _put_in_a(reads_b):
    """A user who may read and update posts in "a" (and, with `reads_b`,
    read them in "b")."""
    writes = ({**READ, "http.PUT": [POST], "http.DELETE": [POST]}, "a")
    return user_with(writes, (READ, "b")) if reads_b else user_with(writes)


@pytest.mark.django_db
@VERSIONED
@READS_B
@VALUES
def test_a_route_that_moves_the_instance_before_write_is_refused(
    served, post_policy, received, reads_b, refused, values
):
    workflow = _v0_workflow()
    user = _put_in_a(reads_b)
    stored = _stored("t", "b")
    before = list(_row(stored))
    # The route moves its instance to a context the user may write before
    # the write: the row stays where it is stored, the write is refused.
    obj = Post.objects.get(pk=stored.pk)
    obj.rbac_context = "a"
    with pytest.raises(refused):
        workflow.write(
            _request(user, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    assert list(_row(stored)) == before
    assert before[0]["rbac_context"] == "b"
    assert received == []


@pytest.mark.django_db
@VERSIONED
@READS_B
@VALUES
def test_a_stale_instance_cannot_write_or_delete_a_moved_row(
    served, post_policy, received, reads_b, refused, values
):
    workflow = _v0_workflow()
    user = _put_in_a(reads_b)
    # Read while the row was in "a", where the user may write it; the row
    # then moved to "b".
    stale = _stored("t", "a")
    _moved(stale, "b")
    before = list(_row(stale))
    with pytest.raises(refused):
        workflow.write(
            _request(user, "post"),
            instance=stale,
            values=values,
            save=_updater(stale, values),
        )
    assert list(_row(stale)) == before
    stale.rbac_context = "a"
    with pytest.raises(refused):
        workflow.delete(_request(user, "delete"), instance=stale)
    assert list(_row(stale)) == before
    assert received == []


def _columns(post):
    """`post`'s column values, as its instance holds them."""
    return {field.attname: getattr(post, field.attname) for field in Post._meta.fields}


@pytest.mark.django_db
@VERSIONED
@READS_B
@VALUES
def test_a_refused_write_or_delete_leaves_the_callers_instance_as_passed(
    served, post_policy, received, reads_b, refused, values
):
    workflow = _v0_workflow()
    user = _put_in_a(reads_b)
    stored = _stored("t", "b")
    before = list(_row(stored))
    # The route's instance holds values of its own: another title and
    # state, and the context the user may write.
    obj = Post.objects.get(pk=stored.pk)
    obj.title, obj.state, obj.rbac_context = "mine", "published", "a"
    own = _columns(obj)
    with pytest.raises(refused):
        workflow.write(
            _request(user, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    # Refused (unreadable: 404, else 403): none of the stored row's columns
    # was copied onto the instance.
    assert _columns(obj) == own
    with pytest.raises(refused):
        workflow.delete(_request(user, "delete"), instance=obj)
    assert _columns(obj) == own
    assert list(_row(stored)) == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_a_write_the_workflow_refuses_leaves_the_callers_instance_as_passed(
    served, post_policy, received
):
    workflow = _v0_workflow()
    user = _put_in_a(False)
    # The policy publishes a draft only with a title.
    stored = _stored("", "a")
    before = list(_row(stored))
    obj = Post.objects.get(pk=stored.pk)
    obj.title = "mine"
    own = _columns(obj)
    publish = {"state": "published"}
    with pytest.raises(WorkflowTransitionError):
        workflow.write(
            _request(user, "post"),
            instance=obj,
            values=publish,
            save=_updater(obj, publish),
        )
    assert _columns(obj) == own
    assert list(_row(stored)) == before
    assert received == []


def _conditioned(*methods, transitions):
    """Grants in "a": read posts and workflow policies, and each of
    `methods` on posts conditioned on ``scrud_workflow`` allowing
    `transitions`."""
    condition = {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": list(transitions),
        }
    }
    return assign_role(
        {**READ, **{f"http.{method}": {POST: condition} for method in methods}}, "a"
    )


@pytest.mark.django_db
@VERSIONED
def test_write_honours_scrud_workflow_conditioned_grants(served, post_policy, received):
    workflow = _v0_workflow()
    publish = {"state": "published"}
    # A PUT grant allowing the publish: write() makes it.
    publisher = _conditioned("PUT", transitions=["publish"])
    post = _stored("t", "a")
    saved = workflow.write(
        _request(publisher, "post"),
        instance=post,
        values=publish,
        save=_updater(post, publish),
    )
    assert saved.state == Post.objects.get(pk=post.pk).state == "published"
    (sent,) = received
    assert sent["transitions"]["a"].transition == "publish"
    # One allowing another transition only: the publish is refused.
    other = _conditioned("PUT", transitions=["retract"])
    draft = _stored("t", "a")
    with pytest.raises(WorkflowTransitionError):
        workflow.write(
            _request(other, "post"),
            instance=draft,
            values=publish,
            save=_updater(draft, publish),
        )
    assert Post.objects.get(pk=draft.pk).state == "draft"
    # A DELETE conditioned on scrud_workflow: the workflow check covers no
    # delete, so it allows none (403).
    deleter = _conditioned("DELETE", transitions=["publish", "retract"])
    with pytest.raises(access.AccessDenied):
        workflow.delete(_request(deleter, "delete"), instance=draft)
    assert Post.objects.filter(pk=draft.pk).exists()
    assert len(received) == 1


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("context", ["b", "__reserved"])
def test_delete_of_an_unreadable_or_reserved_row_is_not_found(
    served, post_policy, received, context
):
    workflow = _v0_workflow()
    # A user who may delete in "a" only.
    deleter = assign_role({**READ, "http.DELETE": [POST]}, "a")
    post = _stored("t", context)
    with pytest.raises(access.ObjectNotFound):
        workflow.delete(_request(deleter, "delete"), instance=post)
    assert Post.objects.filter(pk=post.pk).exists()
    # Not even an instance the route moved to "a" first.
    post.rbac_context = "a"
    with pytest.raises(access.ObjectNotFound):
        workflow.delete(_request(deleter, "delete"), instance=post)
    assert Post.objects.get(pk=post.pk).rbac_context == context
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_write_create_without_rbac_context_gets_the_default(
    served, post_policy, received
):
    workflow = _v0_workflow()
    creator = assign_role(
        {"http.GET": [POST, WORKFLOW_POLICY_TYPE_URI], "http.POST": [POST]}, ""
    )
    values = {"title": "t", "state": "draft"}
    saved = workflow.write(
        _request(creator, "post"),
        instance=None,
        values=values,
        save=lambda: Post.objects.create(**values),
    )
    assert Post.objects.get(pk=saved.pk).rbac_context == ""
    (sent,) = received
    assert sent["action"] == "CREATE"
    # A user who may create in "a" only may not create in the default.
    with pytest.raises(access.AccessDenied):
        workflow.write(
            _request(assign_role({**READ, "http.POST": [POST]}, "a"), "post"),
            instance=None,
            values=values,
            save=lambda: Post.objects.create(**values),
        )
    assert Post.objects.count() == 1


@pytest.mark.django_db
@VERSIONED
def test_write_inherits_the_serving_label(served, post_policy, received):
    workflow = _v0_workflow()
    writer = assign_role({**READ, "http.PUT": [POST], "http.DELETE": [POST]}, "a")
    post = _stored("t", "a")
    publish = {"state": "published"}
    # No api_label, inside a request v1 serves: the write is v1's.
    with serving_as("v1"):
        workflow.write(
            _request(writer, "post"),
            instance=post,
            values=publish,
            save=_updater(post, publish),
        )
        workflow.delete(_request(writer, "delete"), instance=post)
    saved, deleted = received
    assert saved["decision"].api_label == "v1"
    assert saved["api_label"] == "v1"
    assert deleted["api_label"] == "v1"
    # An explicit label wins over the serving one.
    other = _stored("t", "a")
    with serving_as("v1"):
        workflow.write(
            _request(writer, "post"),
            instance=other,
            values=publish,
            save=_updater(other, publish),
            api_label="v0",
        )
    assert received[-1]["decision"].api_label == "v0"


@pytest.mark.django_db
@VERSIONED
@READS_B
@VALUES
def test_a_stray_rbac_contexts_attribute_does_not_change_the_decision(
    served, post_policy, received, reads_b, refused, values
):
    # object_contexts reads an instance's rbac_contexts before its
    # rbac_context column: an attribute the route set on its instance is
    # not where the row is.
    workflow = _v0_workflow()
    user = _put_in_a(reads_b)
    stored = _stored("t", "b")
    before = list(_row(stored))
    obj = Post.objects.get(pk=stored.pk)
    obj.rbac_contexts = ["a"]
    with pytest.raises(refused):
        workflow.write(
            _request(user, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    obj.rbac_contexts = ["a"]
    with pytest.raises(refused):
        workflow.delete(_request(user, "delete"), instance=obj)
    assert list(_row(stored)) == before
    assert received == []


@pytest.fixture
def item_workflow():
    """`tests.checklists.ITEM_WORKFLOW`: ``tests.ChecklistItem`` governed,
    its contexts its checklist's."""
    from .checklists import ITEM_WORKFLOW

    return ITEM_WORKFLOW


def _item_in(context):
    """A checklist in `context` and an item of it, saved as the toolkit
    saves it."""
    from .models import Checklist, ChecklistItem

    checklist = Checklist.objects.create(title="list", rbac_context=context)
    with transitions.checked_save(ChecklistItem):
        return ChecklistItem.objects.create(checklist=checklist, title="t")


def _loaded(item):
    """`item` as a route loads it, its checklist cached
    (``select_related``)."""
    from .models import ChecklistItem

    loaded = ChecklistItem.objects.select_related("checklist").get(pk=item.pk)
    assert "checklist" in loaded._state.fields_cache
    return loaded


def _item_user(*contexts, reads=()):
    """A user who may read, update and delete checklist items in each of
    `contexts`, and read them in each of `reads`."""
    from .checklists import CHECKLIST_ITEM

    read = {"http.GET": [CHECKLIST_ITEM, WORKFLOW_POLICY_TYPE_URI]}
    writes = {**read, "http.PUT": [CHECKLIST_ITEM], "http.DELETE": [CHECKLIST_ITEM]}
    return user_with(
        *[(writes, context) for context in contexts],
        *[(read, context) for context in reads],
    )


def _item_received():
    """The ``scrud_post_save``/``scrud_post_delete`` keyword dicts of
    checklist items sent from now on, and the disconnect."""
    from scrud_django.core.signals import scrud_post_delete, scrud_post_save

    from .checklists import CHECKLIST_ITEM

    sent = []

    def receiver(sender, **kwargs):
        if kwargs.get("resource_type_uri") == CHECKLIST_ITEM:
            sent.append(kwargs)

    for signal in (scrud_post_save, scrud_post_delete):
        signal.connect(receiver, weak=False, dispatch_uid="test-checklist-items")

    def disconnect():
        for signal in (scrud_post_save, scrud_post_delete):
            signal.disconnect(dispatch_uid="test-checklist-items")

    return sent, disconnect


@pytest.fixture
def item_received():
    sent, disconnect = _item_received()
    yield sent
    disconnect()


def _move_checklist(item, context):
    """`item`'s checklist moved to `context` by another request."""
    from .models import Checklist

    Checklist.objects.filter(pk=item.checklist_id).update(rbac_context=context)


def _route_moved(item):
    """A route that loaded `item` (stored in "b") and changed its cached
    checklist's context to "a" before writing."""
    loaded = _loaded(item)
    loaded.checklist.rbac_context = "a"
    return loaded


def _stale(item):
    """A route that loaded `item` while its checklist was in "a"; the
    checklist then moved to "b"."""
    _move_checklist(item, "a")
    loaded = _loaded(item)
    _move_checklist(item, "b")
    return loaded


#: How the route's instance came to see its checklist in "a" while it is
#: stored in "b".
PARENTS = pytest.mark.parametrize(
    "prepare", [_route_moved, _stale], ids=["route-mutated-parent", "stale-parent"]
)


@pytest.mark.django_db
@VERSIONED
@READS_B
@PARENTS
def test_relation_contexts_are_read_from_the_stored_parent(
    served, item_workflow, item_received, reads_b, refused, prepare
):
    from .models import ChecklistItem

    user = _item_user("a", reads=["b"] if reads_b else [])
    item = _item_in("b")
    obj = prepare(item)
    values = {"title": "edited"}
    with pytest.raises(refused):
        item_workflow.write(
            _request(user, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    obj = prepare(item)
    with pytest.raises(refused):
        item_workflow.delete(_request(user, "delete"), instance=obj)
    stored = ChecklistItem.objects.get(pk=item.pk)
    assert stored.title == "t"
    assert item_received == []


def _item_policies():
    """Workflow policies of checklist items: in "b", any draft; in "a", only
    a draft titled "t" (an edited title is in no state there)."""
    from scrud_django.registration import (
        ResourceRegistration,
        workflow_policy_resource_type,
    )

    from .checklists import CHECKLIST_ITEM

    workflow_policy_resource_type()
    for context, draft in (("b", 'state == "draft"'), ("a", 'title == "t"')):
        ResourceRegistration.register(
            {
                "resource_type": CHECKLIST_ITEM,
                "rbac_context": context,
                "initial_states": {"draft": draft},
                "states": {},
                "transitions": {},
            },
            "workflow-policies",
        )


@pytest.mark.django_db
@VERSIONED
@PARENTS
def test_a_write_and_delete_of_a_relation_contexted_row_are_allowed_where_it_is(
    served, item_workflow, item_received, prepare
):
    # The control: the same writes by a user who may write where the
    # parent is stored are allowed, and the workflow reads the stored
    # parent's context too: the decision is "b"'s policy's, and "a"'s,
    # which refuses the edited title, is not consulted.
    from .models import ChecklistItem

    _item_policies()

    user = _item_user("b")
    item = _item_in("b")
    obj = prepare(item)
    values = {"title": "edited"}
    saved = item_workflow.write(
        _request(user, "post"),
        instance=obj,
        values=values,
        save=_updater(obj, values),
    )
    assert saved.title == ChecklistItem.objects.get(pk=item.pk).title == "edited"
    assert obj.checklist.rbac_context == "b"
    (sent,) = item_received
    assert {entry.context for entry in sent["decision"].contexts} == {"b"}
    assert set(sent["transitions"]) == {"b"}
    obj = prepare(item)
    item_workflow.delete(_request(user, "delete"), instance=obj)
    assert not ChecklistItem.objects.filter(pk=item.pk).exists()


def _item_creator():
    """A user who may read and create checklist items in the default
    context ``""`` only (not in "b")."""
    from .checklists import CHECKLIST_ITEM

    return user_with(
        ({"http.GET": [CHECKLIST_ITEM], "http.POST": [CHECKLIST_ITEM]}, ""),
    )


def _create_item_under(item_workflow, user, context):
    """`user` creating an item, through `item_workflow`, under a new
    checklist in `context`: the item's contexts are the checklist's, and
    the values name no ``rbac_context`` (the request is authorized in the
    default ``""``)."""
    from .models import Checklist, ChecklistItem

    checklist = Checklist.objects.create(title="list", rbac_context=context)
    values = {"checklist": checklist, "title": "x"}
    return item_workflow.write(
        _request(user, "post"),
        instance=None,
        values=values,
        save=lambda: ChecklistItem.objects.create(**values),
    )


@pytest.mark.django_db
@VERSIONED
def test_a_create_is_authorized_in_the_contexts_the_row_lands_in(
    served, item_workflow, item_received
):
    # The user may create items in "" only; the item would land in "b",
    # its checklist's context (contexts_for), where the user may not even
    # read it. scoped-rbac's post-save recheck skips an object with no
    # rbac_context or rbac_contexts of its own; the write checks it.
    from scoped_rbac.policy import Permission

    from .checklists import CHECKLIST_ITEM
    from .models import ChecklistItem

    user = _item_creator()
    request = _request(user, "post")
    assert not access.may_act_in(request, Permission("http.POST", CHECKLIST_ITEM), "b")
    with pytest.raises(access.AccessDenied):
        _create_item_under(item_workflow, user, "b")
    assert not ChecklistItem.objects.exists()
    assert item_received == []


@pytest.mark.django_db
@VERSIONED
def test_save_checked_authorizes_a_create_in_the_contexts_the_row_lands_in(
    served, item_workflow, item_received
):
    # The same create through save_checked, as an own-model route calls it
    # after its own authorize_write: refused in the checklist's "b" too.
    from .models import Checklist, ChecklistItem

    checklist = Checklist.objects.create(title="list", rbac_context="b")
    values = {"checklist": checklist, "title": "x"}
    with pytest.raises(access.AccessDenied):
        item_workflow.save_checked(
            _request(_item_creator(), "post"),
            instance=None,
            values=values,
            save=lambda: ChecklistItem.objects.create(**values),
        )
    assert not ChecklistItem.objects.exists()
    assert item_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_create_in_a_bare_string_context_is_checked_in_that_one_context(
    served, item_received
):
    # A contexts_for returning a bare str names one context, as scoped-rbac
    # reads it (access.as_contexts), not one per character: a user who may
    # create items in "" and "a" may not create one landing in "ab".
    from scrud_django.ninja.workflow import ModelWorkflow

    from .checklists import CHECKLIST_ITEM, item_state
    from .models import Checklist, ChecklistItem

    # Built directly, not through workflow_check: the model stays governed
    # by tests.checklists.ITEM_WORKFLOW, and an unversioned workflow checks
    # with its own contexts_for.
    workflow = ModelWorkflow(
        iri=CHECKLIST_ITEM,
        model=ChecklistItem,
        state_of=item_state,
        contexts_for=lambda item: item.checklist.rbac_context,
    )
    create = {"http.GET": [CHECKLIST_ITEM], "http.POST": [CHECKLIST_ITEM]}
    user = user_with((create, ""), (create, "a"))
    checklist = Checklist.objects.create(title="list", rbac_context="ab")
    values = {"checklist": checklist, "title": "x"}
    with pytest.raises(access.AccessDenied):
        workflow.write(
            _request(user, "post"),
            instance=None,
            values=values,
            save=lambda: ChecklistItem.objects.create(**values),
        )
    assert not ChecklistItem.objects.exists()
    assert item_received == []


def _bare_string_item_workflow():
    """A workflow of ``tests.ChecklistItem`` whose ``contexts_for`` returns
    the checklist's ``rbac_context`` as a bare ``str``, built directly (not
    through ``workflow_check``: the model stays governed by
    ``tests.checklists.ITEM_WORKFLOW``, and an unversioned workflow checks
    with its own ``contexts_for``)."""
    from scrud_django.ninja.workflow import ModelWorkflow

    from .checklists import CHECKLIST_ITEM, item_state
    from .models import ChecklistItem

    return ModelWorkflow(
        iri=CHECKLIST_ITEM,
        model=ChecklistItem,
        state_of=item_state,
        contexts_for=lambda item: item.checklist.rbac_context,
    )


def _item_policy_in(context):
    """A stored workflow policy of checklist items in `context` alone: an
    item starts published and may only be archived. In "a" and "b" no
    policy applies, so a check split per character allows anything."""
    from scrud_django.registration import (
        ResourceRegistration,
        workflow_policy_resource_type,
    )

    from .checklists import CHECKLIST_ITEM

    workflow_policy_resource_type()
    ResourceRegistration.register(
        {
            "resource_type": CHECKLIST_ITEM,
            "rbac_context": context,
            "initial_states": {"published": 'state == "published"'},
            "states": {"archived": 'state == "archived"'},
            "transitions": {"archive": {"from": "published", "to": "archived"}},
        },
        "workflow-policies",
    )


def _item_writer():
    """A user who may read, create and update checklist items in "" (where
    a create names its context) and "ab" (where the items land)."""
    from .checklists import CHECKLIST_ITEM

    grants = {
        "http.GET": [CHECKLIST_ITEM],
        "http.POST": [CHECKLIST_ITEM],
        "http.PUT": [CHECKLIST_ITEM],
    }
    return user_with((grants, ""), (grants, "ab"))


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("state, allowed", [("published", True), ("draft", False)])
def test_a_create_in_a_bare_string_context_takes_that_contexts_policy(
    served, item_received, state, allowed
):
    # A contexts_for returning the bare str "ab" puts the item in context
    # "ab" for the workflow check too: the policy of "ab" decides (an item
    # starts published there), not those of "a" and "b" (none).
    from .models import Checklist, ChecklistItem

    workflow = _bare_string_item_workflow()
    _item_policy_in("ab")
    checklist = Checklist.objects.create(title="list", rbac_context="ab")
    values = {"checklist": checklist, "title": "x", "state": state}

    def create():
        return workflow.write(
            _request(_item_writer(), "post"),
            instance=None,
            values=values,
            save=lambda: ChecklistItem.objects.create(**values),
        )

    if not allowed:
        with pytest.raises(WorkflowTransitionError):
            create()
        assert not ChecklistItem.objects.exists()
        assert item_received == []
        return
    create()
    (sent,) = item_received
    assert {entry.context for entry in sent["decision"].contexts} == {"ab"}
    assert set(sent["transitions"]) == {"ab"}


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("state, allowed", [("archived", True), ("draft", False)])
def test_an_update_in_a_bare_string_context_takes_that_contexts_policy(
    served, item_received, state, allowed
):
    # The stored row's contexts (before) and the proposed ones (after) are
    # both the one context "ab": its policy allows published -> archived
    # only.
    from .models import Checklist, ChecklistItem

    workflow = _bare_string_item_workflow()
    _item_policy_in("ab")
    checklist = Checklist.objects.create(title="list", rbac_context="ab")
    with transitions.checked_save(ChecklistItem):
        item = ChecklistItem.objects.create(
            checklist=checklist, title="t", state="published"
        )
    values = {"state": state}

    def update():
        return workflow.write(
            _request(_item_writer(), "post"),
            instance=item,
            values=values,
            save=_updater(item, values),
        )

    if not allowed:
        with pytest.raises(WorkflowTransitionError):
            update()
        assert ChecklistItem.objects.get(pk=item.pk).state == "published"
        assert item_received == []
        return
    update()
    assert ChecklistItem.objects.get(pk=item.pk).state == "archived"
    (sent,) = item_received
    assert {entry.context for entry in sent["decision"].contexts} == {"ab"}
    assert set(sent["transitions"]) == {"ab"}


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("given", ["number", "model instance", "non-str item", "None"])
def test_contexts_for_giving_other_than_str_contexts_is_a_type_error(
    served, item_received, given
):
    # contexts_for gives a str (one context) or an iterable of str. Anything
    # else (a number, a model instance: read as one context that names
    # none; an iterable holding a non-str; None) is the route's bug, not a
    # context: a TypeError naming the model, before anything is saved or
    # sent, never a check run in some other context.
    from scrud_django.ninja.workflow import ModelWorkflow

    from .checklists import CHECKLIST_ITEM, item_state
    from .models import Checklist, ChecklistItem

    checklist = Checklist.objects.create(title="list", rbac_context="ab")
    returned = {
        "number": 5,
        "model instance": checklist,
        "non-str item": ["ab", 5],
        "None": None,
    }[given]
    workflow = ModelWorkflow(
        iri=CHECKLIST_ITEM,
        model=ChecklistItem,
        state_of=item_state,
        contexts_for=lambda item: returned,
    )
    _item_policy_in("ab")
    values = {"checklist": checklist, "title": "x", "state": "published"}
    with pytest.raises(TypeError, match="tests.ChecklistItem"):
        workflow.write(
            _request(_item_writer(), "post"),
            instance=None,
            values=values,
            save=lambda: ChecklistItem.objects.create(**values),
        )
    assert not ChecklistItem.objects.exists()
    assert item_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_delete_whose_contexts_for_gives_a_non_str_is_a_type_error(
    served, item_received
):
    # The delete's object check (on the locked row) reads contexts_for as
    # the save does (contexts_of): ["ab", 5] is a TypeError naming the
    # model, before anything is deleted, not a check in "ab" alone that a
    # deleter there passes.
    from scrud_django.ninja.workflow import ModelWorkflow

    from .checklists import CHECKLIST_ITEM, item_state
    from .models import ChecklistItem

    workflow = ModelWorkflow(
        iri=CHECKLIST_ITEM,
        model=ChecklistItem,
        state_of=item_state,
        contexts_for=lambda item: [item.checklist.rbac_context, 5],
    )
    item = _item_in("ab")
    with pytest.raises(TypeError, match="tests.ChecklistItem gave list holding int"):
        workflow.delete(_request(_item_user("ab"), "delete"), instance=item)
    assert ChecklistItem.objects.filter(pk=item.pk).exists()
    assert item_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_create_where_the_user_may_create_is_allowed(
    served, item_workflow, item_received
):
    # The control: the same user creating an item under a checklist in "".
    from .models import ChecklistItem

    saved = _create_item_under(item_workflow, _item_creator(), "")
    assert ChecklistItem.objects.get(pk=saved.pk).checklist.rbac_context == ""
    (sent,) = item_received
    assert sent["action"] == "CREATE"


@pytest.mark.django_db
@VERSIONED
def test_an_update_moving_a_row_by_its_relation_is_authorized_where_it_lands(
    served, item_workflow, item_received
):
    # The user may update items in "a" only; the update moves the item to
    # a checklist in "b". scoped-rbac's update recheck reads the saved row
    # in contexts_for (an update is rechecked whether or not the object has
    # contexts of its own): this pins that refusal.
    from .models import Checklist, ChecklistItem

    user = _item_user("a")
    item = _item_in("a")
    other = Checklist.objects.create(title="other", rbac_context="b")
    obj = _loaded(item)
    values = {"checklist": other}
    with pytest.raises(access.AccessDenied):
        item_workflow.write(
            _request(user, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    stored = ChecklistItem.objects.get(pk=item.pk)
    assert stored.checklist_id == item.checklist_id
    assert stored.checklist.rbac_context == "a"
    assert item_received == []


#: A strict workflow policy of posts in "b": a draft, with no transition
#: out of it. `tests.versioned.POST_POLICY` (the `post_policy` fixture)
#: lets "a" publish a titled draft.
STRICT_B = {
    "resource_type": POST,
    "rbac_context": "b",
    "initial_states": {"draft": 'state == "draft"'},
    "states": {},
    "transitions": {},
}

#: Whether the route's instance carries a stray ``rbac_contexts``
#: attribute naming "a": the answer is the same either way.
STRAY = pytest.mark.parametrize("stray", [False, True], ids=["plain", "stray-attr"])


def _strict_b():
    from scrud_django.registration import ResourceRegistration

    return ResourceRegistration.register(STRICT_B, "workflow-policies")


def _loaded_post(post, stray):
    """`post` as a route loads it, with a stray ``rbac_contexts = ["a"]``
    when `stray`."""
    obj = Post.objects.get(pk=post.pk)
    if stray:
        obj.rbac_contexts = ["a"]
    return obj


def _refused_by_the_workflow(workflow, user, post, values, stray):
    """`values` written to `post` by `user`, refused by the workflow: the
    error raised (a ``WorkflowTransitionError``, never the 500 of a
    ``CheckedBodyMismatch``)."""
    obj = _loaded_post(post, stray)
    with pytest.raises(WorkflowTransitionError) as raised:
        workflow.write(
            _request(user, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    return raised.value


@pytest.mark.django_db
@VERSIONED
@STRAY
def test_the_stored_contexts_policy_refuses_a_move_whatever_the_instance_says(
    served, post_policy, received, stray
):
    # The user may write in "a" and "b". Leaving "b" for "a" while
    # publishing is checked by "b"'s strict policy, which the row is
    # stored under, not by "a"'s, which a stray rbac_contexts on the
    # instance names.
    _strict_b()
    workflow = _v0_workflow()
    writes = {**READ, "http.PUT": [POST]}
    user = user_with((writes, "a"), (writes, "b"))
    post = _stored("t", "b")
    before = list(_row(post))
    values = {"state": "published", "rbac_context": "a"}
    _refused_by_the_workflow(workflow, user, post, values, stray)
    assert list(_row(post)) == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
@STRAY
def test_a_stray_attribute_gives_the_answer_the_stored_row_gives(
    served, post_policy, received, stray
):
    # No move: the publish of a titled draft stored in "b" is "b"'s
    # strict policy's to refuse, a clean 400, with or without the stray
    # attribute (with it, the check used to decide in "a" and the
    # checked-body check then refused the save with a 500).
    _strict_b()
    workflow = _v0_workflow()
    writes = {**READ, "http.PUT": [POST]}
    user = user_with((writes, "a"), (writes, "b"))
    post = _stored("t", "b")
    before = list(_row(post))
    error = _refused_by_the_workflow(
        workflow, user, post, {"state": "published"}, stray
    )
    assert not isinstance(error, HiddenWorkflowTransitionError)
    assert list(_row(post)) == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
@STRAY
@pytest.mark.parametrize("reads_b", [False, True], ids=["unreadable", "readable"])
def test_a_refusals_hiding_is_decided_on_the_stored_row(
    served, post_policy, received, stray, reads_b
):
    # The user may update posts in "b", and read them only in "a" (and,
    # with reads_b, in "b"). "b"'s strict policy refuses the publish: the
    # refusal is hidden (404) from a user who may not read the stored row,
    # a 400 otherwise, whatever contexts the instance names.
    _strict_b()
    workflow = _v0_workflow()
    grants = [(READ, "a"), ({"http.PUT": [POST]}, "b")]
    if reads_b:
        grants.append((READ, "b"))
    user = user_with(*grants)
    post = _stored("t", "b")
    before = list(_row(post))
    error = _refused_by_the_workflow(
        workflow, user, post, {"state": "published"}, stray
    )
    assert isinstance(error, HiddenWorkflowTransitionError) is not reads_b
    assert list(_row(post)) == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_a_check_stored_refused_on_a_create_still_clears_the_workflow_mark(served):
    # save_checked removes the request's workflow mark however it ends,
    # including the TypeError of a check_stored given for a create.
    from scrud_django.core.authz import (
        _WORKFLOW_AUTHORIZED,
        _mark_workflow_authorized,
    )

    request = _request(user_with(), "post")
    _mark_workflow_authorized(request, type_iri=POST, stored_pk=None)
    assert hasattr(request, _WORKFLOW_AUTHORIZED)
    with pytest.raises(TypeError, match="check_stored"):
        _v0_workflow().save_checked(
            request,
            instance=None,
            values={},
            save=lambda: None,
            check_stored=lambda current: None,
        )
    assert not hasattr(request, _WORKFLOW_AUTHORIZED)


@pytest.mark.django_db
@VERSIONED
def test_a_create_whose_contexts_are_empty_is_refused(served, item_received):
    # contexts_for giving [] puts the item in no context: scoped-rbac's
    # may_act_on(..., []) denies it for anyone but a superuser, so the
    # create is refused, nothing is stored and nothing is sent.
    from scrud_django.ninja.workflow import ModelWorkflow

    from .checklists import CHECKLIST_ITEM, item_state
    from .models import Checklist, ChecklistItem

    workflow = ModelWorkflow(
        iri=CHECKLIST_ITEM,
        model=ChecklistItem,
        state_of=item_state,
        contexts_for=lambda item: [],
    )
    create = {"http.GET": [CHECKLIST_ITEM], "http.POST": [CHECKLIST_ITEM]}
    user = user_with((create, ""), (create, "a"))
    checklist = Checklist.objects.create(title="list", rbac_context="a")
    values = {"checklist": checklist, "title": "x"}
    with pytest.raises(access.AccessDenied):
        workflow.write(
            _request(user, "post"),
            instance=None,
            values=values,
            save=lambda: ChecklistItem.objects.create(**values),
        )
    assert not ChecklistItem.objects.exists()
    assert item_received == []
