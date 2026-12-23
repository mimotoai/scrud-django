"""``ModelWorkflow.write`` and ``.delete``, the entry point of a
hand-written route writing a governed model (`tests.versioned_urls`' ``V0``
workflow of ``tests.Post``), authorize the row as stored, read again and
locked in the write's transaction, never the instance the route passes: a
route that edits the instance first, or passes a stale one, acts on a row
only where the user may write it, as scrud's own-model routes
(``scoped_rbac.ninja.rbac_load``) decide it."""

import base64
import logging
import uuid

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.middleware.csrf import _get_new_csrf_string
from django.test import Client, RequestFactory, override_settings
from django.urls import get_resolver
from ninja import Schema
from scoped_rbac import access

from scrud_django.core import transitions
from scrud_django.core.versions import serving_as
from scrud_django.exceptions import (
    CheckedBodyMismatch,
    HiddenWorkflowTransitionError,
    RequestFieldsInvalidError,
    WorkflowRequirementUnmetError,
    WorkflowTransitionError,
)
from scrud_django.ninja.workflow import (
    _ASSIGNED_KEY_MESSAGE,
    _CHANGED_KEY_MESSAGE,
    _INVALID_KEY_MESSAGE,
    _STORED_KEY_MESSAGE,
    workflow_check,
)
from scrud_django.workflow import WORKFLOW_POLICY_TYPE_URI

from .factories import UserFactory
from .fixtures import assign_role, user_with
from .models import Post
from .versioned import POST, POST_POLICY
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


@pytest.mark.django_db
@VERSIONED
def test_a_write_whose_requirements_are_unmet_saves_nothing(served, received):
    """A governed model's write (#73): its policy's ``publish`` requires a
    title other than "t"; ``write`` refuses an unmet one with the
    requirements' 400 before anything is saved, and allows a met one."""
    from scrud_django.registration import (
        ResourceRegistration,
        workflow_policy_resource_type,
    )

    retitle = {"if": 'title != "t"', "message": "Retitle before publishing."}
    publish_requires = dict(POST_POLICY["transitions"]["publish"], requires=[retitle])
    workflow_policy_resource_type()
    ResourceRegistration.register(
        dict(POST_POLICY, transitions={"publish": publish_requires}),
        "workflow-policies",
    )
    workflow = _v0_workflow()
    user = _put_in_a(False)
    stored = _stored("t", "a")
    before = list(_row(stored))
    publish = {"state": "published"}
    with pytest.raises(WorkflowRequirementUnmetError) as refused:
        workflow.write(
            _request(user, "post"),
            instance=stored,
            values=publish,
            save=_updater(stored, publish),
        )
    assert [entry.data()["requirements"] for entry in refused.value.unmet] == [
        [{"message": "Retitle before publishing."}]
    ]
    assert list(_row(stored)) == before
    assert received == []

    retitled = {"state": "published", "title": "u"}
    post = Post.objects.get(pk=stored.pk)
    saved = workflow.write(
        _request(user, "post"),
        instance=post,
        values=retitled,
        save=_updater(post, retitled),
    )
    assert (saved.title, saved.state) == ("u", "published")
    assert len(received) == 1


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
def test_a_superuser_cannot_write_or_delete_a_row_in_a_reserved_context(
    served, post_policy, received
):
    """The reserved-context guard decides on its own for a user the policies
    do not stop (a superuser overrides them, so the object check would
    allow): a row only an ORM or admin write can store is missing to every
    detail request."""
    workflow = _v0_workflow()
    superuser = UserFactory(is_staff=True, is_superuser=True)
    post = _stored("t", "__reserved")
    before = list(_row(post))
    obj = Post.objects.get(pk=post.pk)
    values = {"title": "edited"}
    with pytest.raises(access.ObjectNotFound):
        workflow.write(
            _request(superuser, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    with pytest.raises(access.ObjectNotFound):
        workflow.delete(_request(superuser, "delete"), instance=obj)
    assert list(_row(post)) == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_a_delete_without_a_delete_grant_is_refused_before_any_lookup(
    served, post_policy, received
):
    """The request-level check runs first: a user with no ``http.DELETE``
    grant is ``AccessDenied`` (403) even for a row that is gone, never the
    ``ObjectNotFound`` (404) a lookup would answer."""
    workflow = _v0_workflow()
    reader = assign_role(READ, "a")
    gone = _stored("t", "a")
    Post.objects.filter(pk=gone.pk).delete()
    with pytest.raises(access.AccessDenied):
        workflow.delete(_request(reader, "delete"), instance=gone)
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
def test_a_superuser_cannot_write_or_delete_a_row_whose_relation_is_reserved(
    served, item_workflow, item_received
):
    """The reserved-context guard reads the contexts ``contexts_for`` gives,
    not only the row's own column: an item of a checklist stored in a
    reserved context (which only an ORM or admin write can store) is
    missing to a superuser's write and delete, as a column-contexted row
    is, and nothing is saved, deleted or sent."""
    from .models import ChecklistItem

    superuser = UserFactory(is_staff=True, is_superuser=True)
    item = _item_in("__reserved")
    obj = ChecklistItem.objects.get(pk=item.pk)
    values = {"title": "edited"}
    with pytest.raises(access.ObjectNotFound):
        item_workflow.write(
            _request(superuser, "post"),
            instance=obj,
            values=values,
            save=_updater(obj, values),
        )
    with pytest.raises(access.ObjectNotFound):
        item_workflow.delete(_request(superuser, "delete"), instance=obj)
    assert ChecklistItem.objects.get(pk=item.pk).title == "t"
    assert item_received == []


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


#: May read and create posts in "a" only: not even read them in "b".
POSTER_A = {"http.GET": [POST, f"{POST}/list"], "http.POST": [POST]}


def _all_posts():
    return list(
        Post.objects.order_by("pk").values("pk", "title", "state", "rbac_context")
    )


def _overwriting_create(values, model=Post):
    """A route's usual create save, ``Model(**values).save()``: with a
    primary key in `values`, Django's save updates the row of that key
    when one is stored."""

    def save():
        obj = model(**values)
        obj.save()
        return obj

    return save


#: Each name `values` may give the primary key by: its field name, its
#: ``attname`` (``id`` for ``Post``) and ``pk``.
KEY_NAMES = pytest.mark.parametrize("key", ["id", "pk"])
#: The stored row named: in "b", where the creator may not read it, and in
#: "a", where it may: the refusal is the same.
VICTIM_CONTEXTS = pytest.mark.parametrize("victim_context", ["b", "a"])


def _refused(error, key, message):
    """`error` is the 400 refusing a create's key under the name `values`
    gave it, with `message`."""
    assert isinstance(error, RequestFieldsInvalidError)
    assert error.status_code == 400
    assert error.errors == {key: [message]}


def _refused_as_a_stored_key(error, key):
    """The 400 of a create naming the key of a stored row (a natural key)."""
    _refused(error, key, _STORED_KEY_MESSAGE)


def _refused_as_an_assigned_key(error, key):
    """The 400 of a create naming a key the database assigns, stored or
    free: refused before any lookup."""
    _refused(error, key, _ASSIGNED_KEY_MESSAGE)


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
@VICTIM_CONTEXTS
def test_a_create_naming_a_stored_auto_key_is_refused(
    served, received, key, victim_context
):
    # The review's reproduction. The user may create posts in "a" only. A
    # create whose values name a stored row's key, saved as routes save a
    # create, would update that row (Django's save updates a row whose key
    # is stored), unchecked by the PUT object check and reported as a
    # CREATE. The database assigns a post's key, so naming one is refused
    # before any lookup, wherever the row is: nothing written, nothing
    # sent.
    victim = _stored("secret", victim_context)
    before = _all_posts()
    values = {key: victim.pk, "title": "pwned", "state": "draft", "rbac_context": "a"}
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _v0_workflow().write(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=_overwriting_create(values),
        )
    _refused_as_an_assigned_key(refused.value, key)
    assert _all_posts() == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
def test_save_checked_refuses_a_create_naming_a_stored_auto_key(served, received, key):
    # The same create through save_checked, as an own-model route calls it
    # after its own authorize_write.
    victim = _stored("secret", "b")
    before = _all_posts()
    values = {key: victim.pk, "title": "pwned", "state": "draft", "rbac_context": "a"}
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _v0_workflow().save_checked(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=_overwriting_create(values),
        )
    _refused_as_an_assigned_key(refused.value, key)
    assert _all_posts() == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("value", ["free", "abc"])
@KEY_NAMES
def test_a_create_naming_a_free_auto_key_is_refused(served, received, key, value):
    # A key no row has, which the database would assign: on PostgreSQL an
    # insert naming it does not advance the sequence, so a later create
    # would be given it and fail. Refused before any lookup, as a value of
    # the wrong type is: no row is written, nothing sent, and a create
    # naming no key still creates.
    _stored("first", "a")
    before = _all_posts()
    free = max(row["pk"] for row in before) + 1000
    named = free if value == "free" else value
    values = {key: named, "title": "t", "state": "draft", "rbac_context": "a"}
    user = assign_role(POSTER_A, "a")
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _v0_workflow().write(
            _request(user, "post"),
            instance=None,
            values=values,
            save=_overwriting_create(values),
        )
    _refused_as_an_assigned_key(refused.value, key)
    assert _all_posts() == before
    assert not Post.objects.filter(pk=free).exists()
    assert received == []
    unkeyed = {"title": "t", "state": "draft", "rbac_context": "a"}
    created = _v0_workflow().write(
        _request(user, "post"),
        instance=None,
        values=unkeyed,
        save=_overwriting_create(unkeyed),
    )
    assert created.pk != free
    assert [sent["action"] for sent in received] == ["CREATE"]


def _update_by_queryset(victim, values):
    """A save that ignores the row `values` would create and updates
    `victim`'s by a queryset (no signal), returning it."""

    def save():
        type(victim).objects.filter(pk=victim.pk).update(**values)
        return type(victim).objects.get(pk=victim.pk)

    return save


def _update_by_model_save(victim, values):
    """A save that ignores the row `values` would create and saves an
    instance with `victim`'s key (an update), returning it."""

    def save():
        obj = type(victim)(pk=victim.pk, **values)
        obj.save()
        return obj

    return save


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("updating", [_update_by_queryset, _update_by_model_save])
def test_a_create_whose_save_updates_a_stored_row_is_rolled_back(
    served, received, updating, caplog
):
    # The values name no key, so nothing is refused before the save; the
    # save updates a stored row instead of inserting one, writing exactly
    # the checked values. The created object was not inserted: refused
    # after the save, as a save that wrote what was not checked (the
    # route's error, not the client's), rolled back, nothing sent.
    victim = _stored("secret", "b")
    before = _all_posts()
    values = {"title": "pwned", "state": "draft", "rbac_context": "a"}
    with pytest.raises(CheckedBodyMismatch):
        _v0_workflow().write(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=updating(victim, values),
        )
    assert _all_posts() == before
    assert received == []
    assert "was not inserted" in caplog.text


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("updating", [_update_by_queryset, _update_by_model_save])
def test_a_create_whose_save_inserts_a_decoy_and_returns_a_stored_row_is_refused(
    served, received, updating, caplog
):
    # The save inserts a row of the workflow's model (a post_save with
    # created, of another key), then updates a stored row with the checked
    # values and returns it. The insert seen is not of the row returned:
    # refused as the route's error, rolled back (the decoy included),
    # nothing sent.
    victim = _stored("secret", "b")
    before = _all_posts()
    values = {"title": "pwned", "state": "draft", "rbac_context": "a"}
    update = updating(victim, values)

    def save():
        Post.objects.create(title="decoy", state="draft", rbac_context="a")
        return update()

    with pytest.raises(CheckedBodyMismatch):
        _v0_workflow().write(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=save,
        )
    assert _all_posts() == before
    assert received == []
    assert "was not inserted" in caplog.text


@pytest.mark.django_db
@VERSIONED
def test_a_create_saving_its_new_row_twice_is_allowed(served, received):
    # A save that inserts the row, then saves it again (an update of the
    # row it inserted): the created object was inserted by this save.
    values = {"title": "mine", "state": "draft", "rbac_context": "a"}

    def save():
        obj = Post(**values)
        obj.save()
        obj.save()
        return obj

    created = _v0_workflow().write(
        _request(assign_role(POSTER_A, "a"), "post"),
        instance=None,
        values=values,
        save=save,
    )
    assert list(_row(created)) == [{**values}]
    assert [sent["action"] for sent in received] == ["CREATE"]


def _own_workflow(iri, model):
    """A workflow of `model` under `iri`, its state the title and state,
    its contexts its ``rbac_context``."""
    from scrud_django.ninja.workflow import ModelWorkflow

    return ModelWorkflow(
        iri=iri,
        model=model,
        state_of=lambda obj: {"title": obj.title, "state": obj.state},
        contexts_for=access.object_contexts,
    )


def _creator_in_a(iri):
    """A user who may read and create `iri` in "a" only."""
    return user_with(({"http.GET": [iri], "http.POST": [iri]}, "a"))


def _receiving(iri, uid):
    """Every ``scrud_post_save`` of `iri` sent while the test runs."""
    from scrud_django.core.signals import scrud_post_save

    sent = []

    def receiver(sender, **kwargs):
        if kwargs.get("resource_type_uri") == iri:
            sent.append(kwargs)

    scrud_post_save.connect(receiver, weak=False, dispatch_uid=uid)
    yield sent
    scrud_post_save.disconnect(dispatch_uid=uid)


TAG = "tests://Tag"


def _tag_workflow():
    """A workflow of ``tests.Tag``, whose key (`slug`) the client chooses."""
    from .models import Tag

    return _own_workflow(TAG, Tag)


@pytest.fixture
def tag_received():
    """Every ``scrud_post_save`` of a tag sent while the test runs."""
    yield from _receiving(TAG, "test-tag-writes")


def _tags():
    from .models import Tag

    return list(Tag.objects.order_by("pk").values())


@pytest.mark.django_db
@VERSIONED
def test_a_natural_key_create_of_a_new_key_creates(served, tag_received):
    from .models import Tag

    values = {"slug": "new", "title": "New", "rbac_context": "a"}
    created = _tag_workflow().write(
        _request(_creator_in_a(TAG), "post"),
        instance=None,
        values=values,
        save=lambda: Tag.objects.create(**values),
    )
    assert created.pk == "new"
    assert list(Tag.objects.values("slug", "title", "rbac_context")) == [values]
    assert [sent["action"] for sent in tag_received] == ["CREATE"]


#: The names a tag's key is given by: its field (name and attname) and pk.
TAG_KEYS = pytest.mark.parametrize("key", ["slug", "pk"])


@pytest.mark.django_db
@VERSIONED
@TAG_KEYS
@VICTIM_CONTEXTS
@pytest.mark.parametrize("entry", ["write", "save_checked"])
def test_a_natural_key_create_of_a_stored_key_is_refused(
    served, tag_received, key, victim_context, entry
):
    # A stored tag in "b", where the creator may not read it, or in "a",
    # where it may: the create names its key, saved as
    # Model(**values).save(), which would update it. Looked up and refused
    # before the save, the same answer wherever the row is, through write
    # and through save_checked: the tag unchanged, nothing sent.
    from .models import Tag

    Tag.objects.create(slug="taken", title="Theirs", rbac_context=victim_context)
    before = _tags()
    values = {key: "taken", "title": "Mine", "rbac_context": "a"}
    with pytest.raises(RequestFieldsInvalidError) as refused:
        getattr(_tag_workflow(), entry)(
            _request(_creator_in_a(TAG), "post"),
            instance=None,
            values=values,
            save=_overwriting_create({**values, "slug": "taken"}, Tag),
        )
    _refused_as_a_stored_key(refused.value, key)
    assert _tags() == before
    assert tag_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_key_stored_between_the_lookup_and_the_save_is_refused(served, tag_received):
    # The values name a natural key no row has when the create looks it
    # up; a concurrent write stores it before the save (simulated in the
    # save, by a write sending no signal, as another request's is not seen
    # in this one), which then updates it. Refused after the save, rolled
    # back, nothing sent: as for a key stored before.
    from .models import Tag

    values = {"slug": "raced", "title": "Mine", "rbac_context": "a"}

    def save():
        Tag.objects.bulk_create([Tag(slug="raced", title="Theirs", rbac_context="b")])
        return _overwriting_create(values, Tag)()

    with pytest.raises(RequestFieldsInvalidError) as refused:
        _tag_workflow().write(
            _request(_creator_in_a(TAG), "post"),
            instance=None,
            values=values,
            save=save,
        )
    _refused_as_a_stored_key(refused.value, "slug")
    assert _tags() == []
    assert tag_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_save_updating_another_row_than_the_named_key_is_a_mismatch(
    served, tag_received, caplog
):
    # The values name a natural key no row has; the save ignores it and
    # updates a stored row of another key. That key was not stored
    # meanwhile: the route's save wrote another row than the one checked,
    # the 500, not the client's 400. Rolled back, nothing sent.
    from .models import Tag

    victim = Tag.objects.create(slug="other", title="Theirs", rbac_context="b")
    before = _tags()
    values = {"slug": "new", "title": "Mine", "rbac_context": "a"}
    unkeyed = {"title": "Mine", "rbac_context": "a"}
    with pytest.raises(CheckedBodyMismatch):
        _tag_workflow().write(
            _request(_creator_in_a(TAG), "post"),
            instance=None,
            values=values,
            save=_update_by_model_save(victim, unkeyed),
        )
    assert _tags() == before
    assert tag_received == []
    assert "was not inserted" in caplog.text


@pytest.mark.django_db
@VERSIONED
def test_a_save_inserting_a_free_named_key_without_post_save_is_a_mismatch(
    served, tag_received, caplog
):
    # The values name a natural key no row has; the route's save inserts
    # it by bulk_create, which sends no post_save, and returns it read
    # back. No row had the key and no save updated one (a concurrent
    # write's race updates it, a post_save without created): the route's
    # error, the 500 logged, not the client's 400. Rolled back, nothing
    # sent.
    from .models import Tag

    values = {"slug": "brand-new", "title": "Mine", "rbac_context": "a"}

    def save():
        Tag.objects.bulk_create([Tag(**values)])
        return Tag.objects.get(slug="brand-new")

    with pytest.raises(CheckedBodyMismatch):
        _tag_workflow().write(
            _request(_creator_in_a(TAG), "post"),
            instance=None,
            values=values,
            save=save,
        )
    assert _tags() == []
    assert tag_received == []
    assert "was not inserted" in caplog.text


def _recorded():
    from scrud_django.ninja import workflow

    return workflow._recorded_saves.get()


@pytest.mark.django_db
@VERSIONED
def test_a_creates_save_recording_ends_with_the_write(served, tag_received):
    # The saves a checked create's save makes are recorded for that create
    # only: once it ends, created or refused after its save, nothing is
    # recorded in this context any more.
    from .models import Tag

    assert _recorded() is None
    values = {"slug": "new", "title": "New", "rbac_context": "a"}
    _tag_workflow().write(
        _request(_creator_in_a(TAG), "post"),
        instance=None,
        values=values,
        save=lambda: Tag.objects.create(**values),
    )
    assert _recorded() is None
    refused = {"slug": "other", "title": "New", "rbac_context": "a"}

    def save():
        Tag.objects.bulk_create([Tag(**refused)])
        return Tag.objects.get(slug="other")

    with pytest.raises(CheckedBodyMismatch):
        _tag_workflow().write(
            _request(_creator_in_a(TAG), "post"),
            instance=None,
            values=refused,
            save=save,
        )
    assert _recorded() is None
    assert [sent["action"] for sent in tag_received] == ["CREATE"]


@pytest.mark.django_db
@VERSIONED
def test_a_checked_create_nested_in_another_creates_save_is_recorded_apart(
    served, received, tag_received
):
    # A post's save first creates a tag through the tag's workflow (a
    # checked create nested in the save), then inserts the post. Each
    # create sees the saves of its own block: both created, each sent once,
    # and nothing is recorded once they end.
    from .models import Tag

    tag_values = {"slug": "nested", "title": "Tag", "rbac_context": "a"}
    post_values = {"title": "mine", "state": "draft", "rbac_context": "a"}

    def save():
        _tag_workflow().write(
            _request(_creator_in_a(TAG), "post"),
            instance=None,
            values=tag_values,
            save=lambda: Tag.objects.create(**tag_values),
        )
        return _overwriting_create(post_values)()

    created = _v0_workflow().write(
        _request(assign_role(POSTER_A, "a"), "post"),
        instance=None,
        values=post_values,
        save=save,
    )
    assert list(_row(created)) == [post_values]
    assert list(Tag.objects.values("slug", "title", "rbac_context")) == [tag_values]
    assert [sent["action"] for sent in received] == ["CREATE"]
    assert [sent["action"] for sent in tag_received] == ["CREATE"]
    assert _recorded() is None


@pytest.mark.django_db
@VERSIONED
def test_a_create_returning_the_row_a_nested_create_of_its_model_inserted_is_refused(
    served, received, caplog
):
    # A post's save runs a checked create of a post nested in it and
    # returns the row that create inserted. That insert is recorded for the
    # nested create only: the outer save inserted no row, so the post it
    # returns is not one it inserted. Refused as the route's error, rolled
    # back (the nested post included). The nested create's CREATE was sent
    # inside the write, before the refusal.
    before = _all_posts()
    values = {"title": "mine", "state": "draft", "rbac_context": "a"}

    def save():
        return _v0_workflow().write(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=_overwriting_create(values),
        )

    with pytest.raises(CheckedBodyMismatch):
        _v0_workflow().write(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=save,
        )
    assert _all_posts() == before
    assert [sent["action"] for sent in received] == ["CREATE"]
    assert "was not inserted" in caplog.text
    assert _recorded() is None


@pytest.mark.django_db(databases=["default", "other"])
@VERSIONED
@pytest.mark.parametrize("updating", [_update_by_queryset, _update_by_model_save])
def test_a_create_whose_save_inserts_its_key_on_another_database_is_refused(
    served, received, updating, caplog
):
    # The write's database is "default". The save inserts a decoy post on
    # "other" with the key of a stored "default" post (a post_save with
    # created, of that key, on another database), then updates the stored
    # post with the checked values and returns it. The insert seen is not
    # on the write's database: refused as the route's error, rolled back,
    # nothing sent.
    from django.db import router

    assert router.db_for_write(Post) == "default"
    victim = _stored("secret", "b")
    before = _all_posts()
    values = {"title": "pwned", "state": "draft", "rbac_context": "a"}
    update = updating(victim, values)

    def save():
        with transitions.checked_save(Post):
            Post.objects.using("other").create(
                pk=victim.pk, title="decoy", state="draft", rbac_context="a"
            )
        return update()

    with pytest.raises(CheckedBodyMismatch):
        _v0_workflow().write(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=save,
        )
    assert _all_posts() == before
    assert received == []
    assert "was not inserted" in caplog.text


class InstanceRouter:
    """Sends a ``tests.Post`` write that names its instance (a model's own
    ``save()``) to `ALIAS`, any other to "default": the write database of
    the model alone (``router.db_for_write(Post)``) is "default"."""

    ALIAS = "other"

    def db_for_write(self, model, **hints):
        if model is Post and hints.get("instance") is not None:
            return self.ALIAS
        return "default"

    def allow_relation(self, obj1, obj2, **hints):
        return True


class SameAliasRouter(InstanceRouter):
    """Reads the instance, as `InstanceRouter` does, and answers "default"."""

    ALIAS = "default"


@pytest.mark.django_db(databases=["default", "other"])
@VERSIONED
def test_a_create_a_router_sends_to_another_alias_is_refused_before_the_check(
    served, received, caplog
):
    # The write's transaction is opened on "default" (the model's write
    # database); the route's save goes where the router sends its instance,
    # "other". scoped-rbac's save_checked finds it saved to another
    # database than the write database and refuses it before reading it back
    # (ImproperlyConfigured: it can neither check nor roll back that save),
    # so the workflow's own check of the insert (CheckedBodyMismatch) is
    # never reached. The rollback covers "default": the row stays on "other".
    user = assign_role(POSTER_A, "a")
    before = _all_posts()
    values = {"title": "elsewhere", "state": "draft", "rbac_context": "a"}
    with override_settings(
        DATABASE_ROUTERS=["tests.test_model_workflow_write.InstanceRouter"]
    ):
        with pytest.raises(ImproperlyConfigured) as refused:
            _v0_workflow().write(
                _request(user, "post"),
                instance=None,
                values=values,
                save=_overwriting_create(values),
            )
    assert str(refused.value) == (
        "Post was saved to database 'other', but its write database is "
        "'default'; the save cannot be checked or rolled back."
    )
    assert _all_posts() == before
    assert list(
        Post.objects.using("other").values("title", "state", "rbac_context")
    ) == [values]
    assert received == []
    assert "was not inserted" not in caplog.text


@pytest.mark.django_db(databases=["default", "other"])
@VERSIONED
def test_a_create_a_router_reads_and_sends_to_the_same_alias_creates(served, received):
    values = {"title": "here", "state": "draft", "rbac_context": "a"}
    with override_settings(
        DATABASE_ROUTERS=["tests.test_model_workflow_write.SameAliasRouter"]
    ):
        created = _v0_workflow().write(
            _request(assign_role(POSTER_A, "a"), "post"),
            instance=None,
            values=values,
            save=_overwriting_create(values),
        )
    assert created._state.db == "default"
    assert list(Post.objects.filter(pk=created.pk).values(*values)) == [values]
    assert not Post.objects.using("other").exists()
    assert [sent["action"] for sent in received] == ["CREATE"]


STORY = "tests://Story"


@pytest.fixture
def story_received():
    """Every ``scrud_post_save`` of a story sent while the test runs."""
    yield from _receiving(STORY, "test-story-writes")


def _create_story(values):
    """A user who may create stories in "a" only creating one from
    `values`, saved as routes save a create, ``Story(**values).save()``.
    ``tests.Story`` inherits ``tests.Entry`` (multi-table), whose key the
    database assigns."""
    from .models import Story

    return _own_workflow(STORY, Story).write(
        _request(_creator_in_a(STORY), "post"),
        instance=None,
        values=values,
        save=_overwriting_create(values, Story),
    )


def _entries():
    from .models import Entry, Story

    return (
        list(Entry.objects.order_by("pk").values()),
        list(Story.objects.order_by("pk").values("pk", "summary")),
    )


#: Each name a story's values may give an entry's key by: the parent's own
#: primary key (``id``), ``pk`` and the parent link (the story's primary
#: key) by its ``attname`` and by its name (an ``Entry``).
STORY_KEYS = pytest.mark.parametrize("key", ["id", "pk", "entry_ptr_id", "entry_ptr"])


def _story_key(key, entry):
    return entry if key == "entry_ptr" else entry.pk


@pytest.mark.django_db
@VERSIONED
@STORY_KEYS
@pytest.mark.parametrize("child", [False, True], ids=["parent-only", "with-child"])
def test_a_child_create_naming_a_stored_auto_key_is_refused(
    served, story_received, key, child
):
    # A stored entry in "b", where the creator may not read it, with no
    # story or with one: saving a story with its key would update the
    # entry's row (Django copies the parent's key onto the link and
    # updates the parent), then insert or update the story. The key is
    # the database's (an entry's AutoField): refused before any lookup,
    # under each name, the entry and story unchanged, nothing sent.
    from .models import Entry, Story

    model = Story if child else Entry
    victim = model.objects.create(title="secret", rbac_context="b")
    entry = Entry.objects.get(pk=victim.pk)
    before = _entries()
    values = {key: _story_key(key, entry), "title": "pwned", "rbac_context": "a"}
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_story(values)
    _refused_as_an_assigned_key(refused.value, key)
    assert _entries() == before
    assert story_received == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("key", ["id", "pk", "entry_ptr_id"])
def test_a_child_create_naming_a_free_auto_key_is_refused(served, story_received, key):
    from .models import Entry

    _create_story({"title": "first", "rbac_context": "a"})
    story_received.clear()
    before = _entries()
    free = Entry.objects.order_by("-pk").values_list("pk", flat=True)[0] + 1000
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_story({key: free, "title": "t", "rbac_context": "a"})
    _refused_as_an_assigned_key(refused.value, key)
    assert _entries() == before
    assert not Entry.objects.filter(pk=free).exists()
    assert story_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_child_create_naming_no_key_creates(served, story_received):
    from .models import Entry, Story

    created = _create_story({"title": "mine", "rbac_context": "a"})
    assert list(Story.objects.values_list("pk", flat=True)) == [created.pk]
    assert list(Entry.objects.values("title", "rbac_context")) == [
        {"title": "mine", "rbac_context": "a"}
    ]
    assert [sent["action"] for sent in story_received] == ["CREATE"]


VOLUME = "tests://Volume"


@pytest.fixture
def volume_received():
    """Every ``scrud_post_save`` of a volume sent while the test runs."""
    yield from _receiving(VOLUME, "test-volume-writes")


def _create_volume(values):
    """A user who may create volumes in "a" only creating one from
    `values`, saved as ``Volume(**values).save()``. ``tests.Volume``
    inherits ``tests.Catalog`` (multi-table), whose key (`number`) the
    client chooses."""
    from .models import Volume

    return _own_workflow(VOLUME, Volume).write(
        _request(_creator_in_a(VOLUME), "post"),
        instance=None,
        values=values,
        save=_overwriting_create(values, Volume),
    )


def _catalogs():
    from .models import Catalog, Volume

    return (
        list(Catalog.objects.order_by("pk").values()),
        list(Volume.objects.order_by("pk").values("pk", "summary")),
    )


#: Each name a volume's values may give a catalog's natural key by: the
#: parent's own primary key (``number``), ``pk`` and the parent link (the
#: volume's primary key) by its ``attname`` and by its name (a
#: ``Catalog``).
VOLUME_KEYS = pytest.mark.parametrize(
    "key", ["number", "pk", "catalog_ptr_id", "catalog_ptr"]
)


@pytest.mark.django_db
@VERSIONED
@VOLUME_KEYS
@pytest.mark.parametrize("child", [False, True], ids=["parent-only", "with-child"])
def test_a_child_create_naming_a_stored_natural_key_is_refused(
    served, volume_received, key, child
):
    # A stored catalog in "b", where the creator may not read it, with no
    # volume (saving a volume with its key would update the catalog's row,
    # then insert the volume, a post_save with created) or with one. The
    # key is looked up on the child and every ancestor: refused before the
    # save under each name, the 400 (not the 500 of an update whose key
    # was not named), both tables unchanged, nothing sent.
    from .models import Catalog, Volume

    model = Volume if child else Catalog
    model.objects.create(number=7, title="secret", rbac_context="b")
    catalog = Catalog.objects.get(pk=7)
    before = _catalogs()
    named = catalog if key == "catalog_ptr" else 7
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_volume({key: named, "title": "pwned", "rbac_context": "a"})
    _refused_as_a_stored_key(refused.value, key)
    assert _catalogs() == before
    assert volume_received == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("key", ["number", "pk", "catalog_ptr_id"])
def test_a_child_create_naming_a_new_natural_key_creates(served, volume_received, key):
    from .models import Catalog, Volume

    created = _create_volume({key: 7, "title": "mine", "rbac_context": "a"})
    assert created.pk == 7
    assert list(Volume.objects.values_list("pk", flat=True)) == [7]
    assert list(Catalog.objects.values("number", "title", "rbac_context")) == [
        {"number": 7, "title": "mine", "rbac_context": "a"}
    ]
    assert [sent["action"] for sent in volume_received] == ["CREATE"]


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("key", ["number", "pk", "catalog_ptr_id"])
def test_a_create_naming_a_key_of_the_wrong_type_is_a_400(served, volume_received, key):
    # A natural key value the field cannot take ("abc" for an integer key)
    # is the client's error: 400 keyed by the name used, not the
    # ValueError (a 500) of the lookup or the save.
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_volume({key: "abc", "title": "t", "rbac_context": "a"})
    _refused(refused.value, key, _INVALID_KEY_MESSAGE)
    assert _catalogs() == ([], [])
    assert volume_received == []


def _no_error_logged(caplog):
    """Nothing was logged at ERROR or above: the refusal is the client's
    400, not a route's fault (a logged ``CheckedBodyMismatch``)."""
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


#: A tag's natural key given as ``None``, by each name, and beside a key
#: (Django's ``Model.__init__`` sets ``pk`` after the fields, so the
#: ``None`` wins): keyed by the name given ``None``.
TAG_NONE_KEYS = pytest.mark.parametrize(
    "named, key",
    [({"slug": None}, "slug"), ({"pk": None}, "pk"), ({"slug": "x", "pk": None}, "pk")],
    ids=["slug", "pk", "slug-beside-pk"],
)


@pytest.mark.django_db
@VERSIONED
@TAG_NONE_KEYS
@pytest.mark.parametrize("entry", ["write", "save_checked"])
def test_a_create_naming_a_natural_key_none_is_a_400(
    served, tag_received, caplog, named, key, entry
):
    # Nothing assigns a natural key: None is a value the key field cannot
    # take, the client's 400 keyed by the name used, before any lookup or
    # save. It was taken as "the database assigns it", passed every check
    # before the save and was refused after it, a logged 500.
    from .models import Tag

    values = {**named, "title": "Mine", "rbac_context": "a"}
    with pytest.raises(RequestFieldsInvalidError) as refused:
        getattr(_tag_workflow(), entry)(
            _request(_creator_in_a(TAG), "post"),
            instance=None,
            values=values,
            save=_overwriting_create(values, Tag),
        )
    _refused(refused.value, key, _INVALID_KEY_MESSAGE)
    assert _tags() == []
    assert tag_received == []
    _no_error_logged(caplog)


@pytest.mark.django_db
@VERSIONED
@VOLUME_KEYS
def test_a_child_create_naming_a_natural_parent_key_none_is_a_400(
    served, volume_received, caplog, key
):
    # The chain of a volume's keys ends at the catalog's natural key: no
    # name of it given None is assigned by the database.
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_volume({key: None, "title": "t", "rbac_context": "a"})
    _refused(refused.value, key, _INVALID_KEY_MESSAGE)
    assert _catalogs() == ([], [])
    assert volume_received == []
    _no_error_logged(caplog)


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
def test_a_create_naming_an_auto_key_none_creates(served, received, key):
    # A key the database assigns given None names no key: the database
    # assigns it, as when the values leave it out.
    values = {key: None, "title": "t", "state": "draft", "rbac_context": "a"}
    created = _v0_workflow().write(
        _request(assign_role(POSTER_A, "a"), "post"),
        instance=None,
        values=values,
        save=_overwriting_create(values),
    )
    assert created.pk is not None
    assert list(_row(created)) == [
        {"title": "t", "state": "draft", "rbac_context": "a"}
    ]
    assert [sent["action"] for sent in received] == ["CREATE"]


@pytest.mark.django_db
@VERSIONED
@STORY_KEYS
def test_a_child_create_naming_an_auto_parent_key_none_creates(
    served, story_received, key
):
    from .models import Entry, Story

    created = _create_story({key: None, "title": "mine", "rbac_context": "a"})
    assert list(Story.objects.values_list("pk", flat=True)) == [created.pk]
    assert list(Entry.objects.values("title", "rbac_context")) == [
        {"title": "mine", "rbac_context": "a"}
    ]
    assert [sent["action"] for sent in story_received] == ["CREATE"]


#: Integer key values the field's to_python takes or overflows on, and no
#: database column can hold: infinity (``int()`` of it overflows) and a
#: value beyond 64 bits (beyond every backend's range for the field:
#: 32 bits for an ``IntegerField`` on PostgreSQL, MySQL and MariaDB, 64
#: on SQLite).
UNSTORABLE = pytest.mark.parametrize(
    "unstorable",
    [float("inf"), float("-inf"), 10**30, -(10**30)],
    ids=["inf", "-inf", "huge", "-huge"],
)


@pytest.mark.django_db
@VERSIONED
@UNSTORABLE
@pytest.mark.parametrize("key", ["number", "pk", "catalog_ptr_id"])
def test_a_create_naming_a_key_no_column_can_hold_is_a_400(
    served, volume_received, key, unstorable
):
    # Not the OverflowError of to_python (a 500), nor the error of the
    # INSERT (a 500: the lookup finds nothing): the 400 of a key value the
    # field cannot take, before any lookup, nothing written.
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_volume({key: unstorable, "title": "t", "rbac_context": "a"})
    _refused(refused.value, key, _INVALID_KEY_MESSAGE)
    assert _catalogs() == ([], [])
    assert volume_received == []


@pytest.mark.django_db
@VERSIONED
@UNSTORABLE
@pytest.mark.parametrize("key", ["number", "pk", "catalog_ptr_id"])
def test_an_update_naming_a_key_no_column_can_hold_is_a_400(
    served, volume_received, key, unstorable
):
    from .models import Volume

    mine = Volume.objects.create(number=5, title="mine", rbac_context="a")
    before = _catalogs()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(VOLUME, Volume, mine.pk, {key: unstorable, "title": "edited"})
    _refused(refused.value, key, _INVALID_KEY_MESSAGE)
    assert _catalogs() == before
    assert volume_received == []


CATALOG = "tests://Catalog"
ENTRY = "tests://Entry"


class CatalogOut(Schema):
    """A catalog's JSON, its natural key optional: the state of a create
    naming none."""

    number: int | None = None
    title: str
    state: str
    rbac_context: str


class VolumeOut(CatalogOut):
    """A volume's JSON, its parent link included."""

    catalog_ptr_id: int | None = None
    summary: str


class EntryOut(Schema):
    """An entry's JSON, its key (the database's) optional."""

    id: int | None = None
    title: str
    state: str
    rbac_context: str


class StoryOut(EntryOut):
    """A story's JSON, its parent link included."""

    entry_ptr_id: int | None = None
    summary: str


@pytest.fixture
def schema_workflow(served, monkeypatch):
    """``workflow_check(iri, model=..., schema_out=...)`` (its state the
    schema's JSON), governing the model into a copy of the registry of
    governed models that the test discards. The URLconfs that govern models
    are imported first, so that none governs them into the copy."""
    get_resolver().url_patterns  # noqa: B018 (governs the URLconf's models)
    import tests.own_model_urls  # noqa: F401 (tests.own_models governs Article)

    monkeypatch.setattr(transitions, "_GOVERNED", dict(transitions._GOVERNED))

    def build(iri, model, schema_out):
        return workflow_check(iri, model=model, schema_out=schema_out)

    return build


def _create_by_schema(build, iri, model_name, schema_out, values):
    """A user who may create `iri` in "a" only creating one from `values`
    through the workflow of `schema_out`, saved as ``Model(**values).save()``."""
    from . import models

    model = getattr(models, model_name)
    return build(iri, model, schema_out).write(
        _request(_creator_in_a(iri), "post"),
        instance=None,
        values=values,
        save=_overwriting_create(values, model),
    )


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "iri, model_name, schema_out, key",
    [
        (CATALOG, "Catalog", CatalogOut, "number"),
        (CATALOG, "Catalog", CatalogOut, "pk"),
        (VOLUME, "Volume", VolumeOut, "number"),
        (VOLUME, "Volume", VolumeOut, "pk"),
        (VOLUME, "Volume", VolumeOut, "catalog_ptr_id"),
    ],
)
def test_a_wrong_type_key_is_a_400_for_a_schema_out_workflow(
    schema_workflow, volume_received, iri, model_name, schema_out, key
):
    # A workflow built with schema_out reads the proposed state through the
    # schema, which cannot take "abc" for an integer key: the key is the
    # client's error, refused before the state is read, the 400 keyed by
    # the name used, not the schema's TypeError (a 500).
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_by_schema(
            schema_workflow,
            iri,
            model_name,
            schema_out,
            {key: "abc", "title": "t", "rbac_context": "a"},
        )
    _refused(refused.value, key, _INVALID_KEY_MESSAGE)
    assert _catalogs() == ([], [])
    assert volume_received == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "iri, model_name, schema_out, key",
    [
        (ENTRY, "Entry", EntryOut, "id"),
        (ENTRY, "Entry", EntryOut, "pk"),
        (STORY, "Story", StoryOut, "id"),
        (STORY, "Story", StoryOut, "pk"),
        (STORY, "Story", StoryOut, "entry_ptr_id"),
    ],
)
def test_a_wrong_type_auto_key_is_a_400_for_a_schema_out_workflow(
    schema_workflow, story_received, iri, model_name, schema_out, key
):
    # A key the database assigns, given a value its field cannot take, is
    # refused as any key the database assigns, before the schema reads the
    # proposed state (which would raise its TypeError, a 500).
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_by_schema(
            schema_workflow,
            iri,
            model_name,
            schema_out,
            {key: "abc", "title": "t", "rbac_context": "a"},
        )
    _refused_as_an_assigned_key(refused.value, key)
    assert _entries() == ([], [])
    assert story_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_schema_out_create_naming_a_valid_natural_key_creates(
    schema_workflow, volume_received
):
    # The same workflow creates when its natural key is a value the field
    # takes.
    from .models import Catalog

    created = _create_by_schema(
        schema_workflow,
        CATALOG,
        "Catalog",
        CatalogOut,
        {"number": 3, "title": "t", "rbac_context": "a"},
    )
    assert created.pk == 3
    assert list(Catalog.objects.values_list("pk", flat=True)) == [3]


@pytest.mark.django_db
@VERSIONED
@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="follow-up checked-create-mti-parent-race: the after-save check "
    "sees the child's row only, not the ancestor row its save updates",
)
def test_a_child_create_whose_save_sets_the_parent_link_is_refused(
    served, story_received
):
    # The values name no key; the route's save sets the parent link itself
    # to a stored entry in "b", where the creator may not read it. Django
    # updates the entry's row (no signal) and inserts the story (a
    # post_save of Story with created), so the after-save check passes and
    # the entry is overwritten and moved into "a". Pinned as today's
    # behaviour: when it is refused, rolled back and nothing sent, this
    # test passes and strict xfail fails it, to be made a plain test.
    from .models import Entry, Story

    victim = Entry.objects.create(title="secret", rbac_context="b")
    before = _entries()
    values = {"title": "pwned", "rbac_context": "a"}

    def save():
        obj = Story(entry_ptr_id=victim.pk, **values)
        obj.save()
        return obj

    with pytest.raises((RequestFieldsInvalidError, CheckedBodyMismatch)):
        _own_workflow(STORY, Story).write(
            _request(_creator_in_a(STORY), "post"),
            instance=None,
            values=values,
            save=save,
        )
    assert _entries() == before
    assert story_received == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="follow-up checked-create-mti-parent-race: a natural-key parent "
    "row stored after the lookup is updated, unseen by the after-save check",
)
def test_a_parent_row_stored_between_the_lookup_and_the_save_is_refused(
    served, volume_received
):
    # The values name a catalog number no row has when the create looks it
    # up; a concurrent write stores that catalog before the save (simulated
    # in the save by a bulk_create, which sends no signal). Saving the
    # volume updates the catalog's row (no signal) and inserts the volume
    # (created): accepted today. Pinned as today's behaviour, as above.
    from .models import Catalog, Volume

    values = {"number": 7, "title": "Mine", "rbac_context": "a"}

    def save():
        Catalog.objects.bulk_create(
            [Catalog(number=7, title="Theirs", rbac_context="b")]
        )
        return _overwriting_create(values, Volume)()

    with pytest.raises((RequestFieldsInvalidError, CheckedBodyMismatch)):
        _create_volume_with(values, save)
    assert _catalogs() == ([], [])
    assert volume_received == []


def _create_volume_with(values, save):
    """`_create_volume`, saved by `save`."""
    from .models import Volume

    return _own_workflow(VOLUME, Volume).write(
        _request(_creator_in_a(VOLUME), "post"),
        instance=None,
        values=values,
        save=save,
    )


@pytest.fixture
def entry_received():
    """Every ``scrud_post_save`` of an entry sent while the test runs."""
    yield from _receiving(ENTRY, "test-entry-writes")


@pytest.mark.django_db
@VERSIONED
def test_a_parent_create_whose_save_inserts_a_subclass_is_a_mismatch(
    served, entry_received, caplog
):
    # An Entry workflow whose save creates a Story (a subclass): the row
    # the save inserted is a Story's (post_save's sender), not an instance
    # of the workflow's own concrete model, so the create is refused as
    # the route's error, rolled back, nothing sent. A create's save must
    # insert an instance of the workflow's own concrete model.
    from .models import Entry, Story

    values = {"title": "t", "rbac_context": "a"}
    with pytest.raises(CheckedBodyMismatch):
        _own_workflow(ENTRY, Entry).write(
            _request(_creator_in_a(ENTRY), "post"),
            instance=None,
            values=values,
            save=lambda: Story.objects.create(**values),
        )
    assert _entries() == ([], [])
    assert entry_received == []
    assert "was not inserted" in caplog.text


@pytest.fixture
def catalog_received():
    """Every ``scrud_post_save`` of a catalog sent while the test runs."""
    yield from _receiving(CATALOG, "test-catalog-writes")


@pytest.mark.django_db
@VERSIONED
def test_a_parent_create_inserting_a_subclass_at_a_free_named_key_is_a_mismatch(
    served, catalog_received, caplog
):
    # As above, with the natural key the values name, which no row has:
    # the save inserts a Volume of that number (post_save's sender a
    # subclass). No row of the key was stored meanwhile (no save updated
    # it): the route's error, the 500 logged, not the client's 400. Rolled
    # back, nothing sent.
    from .models import Catalog, Volume

    values = {"number": 41, "title": "t", "rbac_context": "a"}
    with pytest.raises(CheckedBodyMismatch):
        _own_workflow(CATALOG, Catalog).write(
            _request(_creator_in_a(CATALOG), "post"),
            instance=None,
            values=values,
            save=lambda: Volume.objects.create(**values),
        )
    assert _catalogs() == ([], [])
    assert catalog_received == []
    assert "was not inserted" in caplog.text


CLIP = "tests://Clip"
DIGEST = "tests://Digest"


@pytest.fixture
def clip_received():
    """Every ``scrud_post_save`` of a clip sent while the test runs."""
    yield from _receiving(CLIP, "test-clip-writes")


@pytest.fixture
def digest_received():
    """Every ``scrud_post_save`` of a digest sent while the test runs."""
    yield from _receiving(DIGEST, "test-digest-writes")


def _updater_in_a(iri):
    """A user who may read and update `iri` in "a" only."""
    return user_with(({"http.GET": [iri], "http.PUT": [iri]}, "a"))


def _update(iri, model, pk, values, entry="write"):
    """A user who may update `iri` in "a" only updating the stored row
    `pk` of `model` with `values`, through `entry` (``write`` or
    ``save_checked``), saved as a hand-written route saves an update
    (`_updater`: `values` set on the instance it loaded, then
    ``save()``)."""
    obj = model.objects.get(pk=pk)
    return getattr(_own_workflow(iri, model), entry)(
        _request(_updater_in_a(iri), "put"),
        instance=obj,
        values=values,
        save=_updater(obj, values),
    )


def _clips():
    from .models import Clip, Entry

    return (
        list(Entry.objects.order_by("pk").values()),
        list(Clip.objects.order_by("pk").values("pk", "entry_ptr_id", "summary")),
    )


def _digests():
    from .models import Digest, Entry, Memo

    return (
        list(Entry.objects.order_by("pk").values()),
        list(Memo.objects.order_by("pk").values()),
        list(Digest.objects.order_by("pk").values("pk", "entry_ptr_id", "memo_ptr_id")),
    )


def _key_of(key, row):
    """The value naming `row` under the name `key`: a parent link by its
    name (``entry_ptr``, ``memo_ptr``) takes the parent instance, every
    other name its key."""
    return row if key.endswith("_ptr") else row.pk


def _mine_clip():
    """A clip in "a", where the updater may write it."""
    from .models import Clip

    return Clip.objects.create(code="mine", title="mine", rbac_context="a")


#: Each name a clip's values may give its entry's key by: the entry's own
#: primary key (``id``) and the parent link, which is not the clip's
#: primary key (``code`` is), by its ``attname`` and by its name.
CLIP_ENTRY_KEYS = pytest.mark.parametrize("key", ["id", "entry_ptr_id", "entry_ptr"])


@pytest.mark.django_db
@VERSIONED
@CLIP_ENTRY_KEYS
@VICTIM_CONTEXTS
@pytest.mark.parametrize("entry", ["write", "save_checked"])
def test_a_child_update_naming_another_parents_key_is_refused(
    served, clip_received, key, victim_context, entry
):
    # The review's reproduction. The user may update clips in "a" only. An
    # update of its clip naming another entry's key (in "b", where it may
    # not read it, or in "a"), saved as routes save an update, would save
    # the entry's row at that key (Django's _save_parents), overwriting it
    # and moving it to "a", while the clip's own primary key (code) is
    # unchanged, so scoped-rbac's PrimaryKeyChanged never fires. Refused
    # before the save under each name, through write and save_checked:
    # both entries and the clip unchanged, nothing sent.
    from .models import Entry

    mine = _mine_clip()
    victim = Entry.objects.create(title="secret", rbac_context=victim_context)
    before = _clips()
    values = {key: _key_of(key, victim), "title": "pwned", "rbac_context": "a"}
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(CLIP, type(mine), mine.pk, values, entry)
    _refused(refused.value, key, _CHANGED_KEY_MESSAGE)
    assert _clips() == before
    assert clip_received == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("key", ["code", "pk"])
@pytest.mark.parametrize("other", ["stored", "free"])
def test_a_child_update_naming_another_primary_key_is_refused(
    served, clip_received, key, other
):
    # The clip's own natural key, another clip's or one no row has: the
    # save would update that clip or insert one. Refused before the save.
    from .models import Clip

    mine = _mine_clip()
    if other == "stored":
        Clip.objects.create(code="other", title="secret", rbac_context="b")
    before = _clips()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(CLIP, Clip, mine.pk, {key: "other", "title": "pwned"})
    _refused(refused.value, key, _CHANGED_KEY_MESSAGE)
    assert _clips() == before
    assert clip_received == []


#: Each name a digest's values may give a parent's key by, and the parent
#: it names: the first parent's (``Entry``: its ``id``, ``pk`` and the
#: link that is the digest's primary key) and the second parent's
#: (``Memo``: its ``memo_id`` and its link, which is no primary key of the
#: digest's).
DIGEST_KEYS = pytest.mark.parametrize(
    "key, parent",
    [
        ("id", "entry"),
        ("pk", "entry"),
        ("entry_ptr_id", "entry"),
        ("entry_ptr", "entry"),
        ("memo_id", "memo"),
        ("memo_ptr_id", "memo"),
        ("memo_ptr", "memo"),
    ],
)


def _mine_digest():
    """A digest in "a", where the updater may write it."""
    from .models import Digest

    return Digest.objects.create(title="mine", rbac_context="a", note="mine")


@pytest.mark.django_db
@VERSIONED
@DIGEST_KEYS
def test_a_multiple_inheritance_update_naming_another_parents_key_is_refused(
    served, digest_received, key, parent
):
    # The second reproduction: an update of a digest naming another memo's
    # key (the second parent, whose link is not the digest's primary key)
    # would save the memo's row at that key, overwriting it. The same for
    # the first parent's key, which a save would refuse only afterwards
    # (scoped-rbac's PrimaryKeyChanged). Refused before the save under each
    # name: every row unchanged, nothing sent.
    from .models import Digest, Entry, Memo

    mine = _mine_digest()
    if parent == "memo":
        victim = Memo.objects.create(note="secret")
    else:
        victim = Entry.objects.create(title="secret", rbac_context="b")
    before = _digests()
    values = {key: _key_of(key, victim), "title": "pwned", "note": "pwned"}
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(DIGEST, Digest, mine.pk, values)
    _refused(refused.value, key, _CHANGED_KEY_MESSAGE)
    assert _digests() == before
    assert digest_received == []


def _parent_named(key, row):
    """The parent instance of `row` that the link `key` names (``entry_ptr``
    or ``memo_ptr``)."""
    return getattr(row, key)


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("key", ["code", "id", "entry_ptr_id", "entry_ptr"])
def test_a_child_update_echoing_its_stored_keys_is_accepted(served, clip_received, key):
    # A client echoing the stored key back under any name changes nothing:
    # the update is written and sent. (Not ``pk``: below.)
    from .models import Clip

    mine = _mine_clip()
    value = _parent_named(key, mine) if key == "entry_ptr" else getattr(mine, key)
    updated = _update(CLIP, Clip, mine.pk, {key: value, "title": "edited"})
    assert updated.pk == "mine"
    assert list(Clip.objects.values("code", "entry_ptr_id", "title")) == [
        {"code": "mine", "entry_ptr_id": mine.entry_ptr_id, "title": "edited"}
    ]
    assert [sent["action"] for sent in clip_received] == ["UPDATE"]


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("key", ["id", "entry_ptr_id", "pk"])
def test_a_child_update_echoing_its_key_as_text_is_accepted(
    served, story_received, key
):
    # A story's primary key is its parent link: Django's save copies the
    # entry's key, as the route's save set it ("1" for 1), onto the link,
    # which scoped-rbac's PrimaryKeyChanged then compares with the stored
    # key as it is. Every key the save holds equal to the stored one is
    # given the stored value: accepted, the title saved.
    from .models import Story

    mine = Story.objects.create(title="mine", rbac_context="a")
    updated = _update(STORY, Story, mine.pk, {key: str(mine.pk), "title": "edited"})
    assert updated.pk == mine.pk
    assert list(Story.objects.values("pk", "title", "rbac_context")) == [
        {"pk": mine.pk, "title": "edited", "rbac_context": "a"}
    ]
    assert [sent["action"] for sent in story_received] == ["UPDATE"]


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("key", ["id", "entry_ptr_id"])
def test_an_own_key_child_update_echoing_its_parent_key_as_text_is_accepted(
    served, clip_received, key
):
    from .models import Clip

    mine = _mine_clip()
    updated = _update(
        CLIP, Clip, mine.pk, {key: str(getattr(mine, key)), "title": "edited"}
    )
    assert updated.pk == "mine"
    assert list(Clip.objects.values("code", "entry_ptr_id", "title")) == [
        {"code": "mine", "entry_ptr_id": mine.entry_ptr_id, "title": "edited"}
    ]
    assert [sent["action"] for sent in clip_received] == ["UPDATE"]


@pytest.mark.django_db
@VERSIONED
def test_a_child_update_naming_pk_is_refused_as_it_sets_the_parents_key(
    served, clip_received
):
    # Django's Model.pk setter also sets each parent's key whose link is not
    # the primary key: ``pk`` "mine" on a clip sets its entry's integer
    # ``id`` to "mine" too (a ValueError, a 500, in the save). Refused
    # before the save as a key the field cannot take, even echoing the
    # clip's own code: nothing written, nothing sent.
    from .models import Clip

    mine = _mine_clip()
    before = _clips()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(CLIP, Clip, mine.pk, {"pk": "mine", "title": "edited"})
    _refused(refused.value, "pk", _INVALID_KEY_MESSAGE)
    assert _clips() == before
    assert clip_received == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("memo_key", [500, 600], ids=["same-keys", "other-keys"])
def test_a_multiple_inheritance_update_echoing_pk_must_hold_every_parents_key(
    served, digest_received, memo_key
):
    # ``pk`` on a digest sets its primary key (the entry's link) and the
    # second parent's key (Django's Model.pk setter). Echoing the stored pk
    # is accepted only when it is the memo's key too; otherwise the save
    # would write the memo of that key (here a stored one, overwriting it):
    # refused before the save, every row unchanged, nothing sent.
    from .models import Digest, Memo

    Memo.objects.create(memo_id=500 if memo_key != 500 else 700, note="secret")
    mine = Digest.objects.create(
        id=500, memo_id=memo_key, title="mine", rbac_context="a", note="mine"
    )
    before = _digests()
    values = {"pk": 500, "note": "edited"}
    if memo_key == 500:
        _update(DIGEST, Digest, mine.pk, values)
        assert Digest.objects.get(pk=500).note == "edited"
        assert [sent["action"] for sent in digest_received] == ["UPDATE"]
        return
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(DIGEST, Digest, mine.pk, values)
    _refused(refused.value, "pk", _CHANGED_KEY_MESSAGE)
    assert _digests() == before
    assert digest_received == []


#: The names of `DIGEST_KEYS` but ``pk`` (above).
DIGEST_ECHOED_KEYS = pytest.mark.parametrize(
    "key", ["id", "entry_ptr_id", "entry_ptr", "memo_id", "memo_ptr_id", "memo_ptr"]
)


@pytest.mark.django_db
@VERSIONED
@DIGEST_ECHOED_KEYS
def test_a_multiple_inheritance_update_echoing_its_stored_keys_is_accepted(
    served, digest_received, key
):
    from .models import Digest

    # The memo's key is not the entry's: each is echoed as stored.
    mine = Digest.objects.create(
        id=800, memo_id=900, title="mine", rbac_context="a", note="mine"
    )
    value = _parent_named(key, mine) if key.endswith("_ptr") else getattr(mine, key)
    _update(DIGEST, Digest, mine.pk, {key: value, "note": "edited"})
    assert list(Digest.objects.values("pk", "memo_ptr_id", "note")) == [
        {"pk": mine.pk, "memo_ptr_id": mine.memo_ptr_id, "note": "edited"}
    ]
    assert [sent["action"] for sent in digest_received] == ["UPDATE"]


def _write_post(mine, values):
    """The updater in "a" updating the post `mine` with `values` through
    the legacy API's workflow, saved by `_updater`."""
    obj = Post.objects.get(pk=mine.pk)
    return _v0_workflow().write(
        _request(_put_in_a(False), "put"),
        instance=obj,
        values=values,
        save=_updater(obj, values),
    )


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
@pytest.mark.parametrize("other", ["stored", "stored-text", "free", "none"])
def test_a_plain_update_naming_another_key_is_refused_before_the_save(
    served, post_policy, received, key, other
):
    # A plain model's update naming its own primary key with another value
    # (a stored post's, in "b"; one no row has; None, which a save would
    # insert as a new row) is refused before the save with the 400 keyed
    # by the name used. 0.18.0 refused it only after the save, with
    # scoped-rbac's PrimaryKeyChanged (also a 400), rolled back.
    mine = _stored("mine", "a")
    victim = _stored("secret", "b")
    value = {
        "stored": victim.pk,
        "stored-text": str(victim.pk),
        "free": victim.pk + 1000,
        "none": None,
    }[other]
    before = _all_posts()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _write_post(mine, {key: value, "title": "edited"})
    _refused(refused.value, key, _CHANGED_KEY_MESSAGE)
    assert _all_posts() == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
def test_a_plain_update_echoing_its_stored_key_is_accepted(
    served, post_policy, received, key
):
    mine = _stored("mine", "a")
    _write_post(mine, {key: mine.pk, "title": "edited"})
    assert _row(mine).get()["title"] == "edited"
    assert [sent["action"] for sent in received] == ["UPDATE"]


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
def test_a_plain_update_echoing_its_stored_key_as_text_is_accepted(
    served, post_policy, received, key
):
    # The key echoed back in another Python form than the field's ("7" for
    # 7, as a body carries it) is the stored key: accepted, the other
    # values saved. It was refused after the save by scoped-rbac's
    # PrimaryKeyChanged (a 400, rolled back), which compares the saved
    # object's key as it is: the saved object holds the stored key.
    mine = _stored("mine", "a")
    saved = _write_post(mine, {key: str(mine.pk), "title": "edited"})
    assert saved.pk == mine.pk
    assert list(_row(mine)) == [
        {"title": "edited", "state": "draft", "rbac_context": "a"}
    ]
    assert [sent["action"] for sent in received] == ["UPDATE"]


TICKET = "tests://Ticket"


@pytest.fixture
def ticket_received():
    """Every ``scrud_post_save`` of a ticket sent while the test runs."""
    yield from _receiving(TICKET, "test-ticket-writes")


def _tickets():
    from .models import Ticket

    return list(Ticket.objects.order_by("title").values())


def _mine_ticket():
    """A ticket in "a", where the updater may write it."""
    from .models import Ticket

    return Ticket.objects.create(title="mine", rbac_context="a")


#: A UUID key echoed back: as the field's value, as its JSON text, in
#: upper case and as hex without hyphens (all the same UUID).
UUID_FORMS = {
    "uuid": lambda key: key,
    "text": str,
    "upper": lambda key: str(key).upper(),
    "hex": lambda key: key.hex,
}


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
@pytest.mark.parametrize("form", list(UUID_FORMS))
@pytest.mark.parametrize("entry", ["write", "save_checked"])
def test_an_update_echoing_a_uuid_key_in_any_form_is_accepted(
    served, ticket_received, key, form, entry
):
    from .models import Ticket

    mine = _mine_ticket()
    echo = UUID_FORMS[form](mine.pk)
    saved = _update(TICKET, Ticket, mine.pk, {key: echo, "title": "edited"}, entry)
    assert saved.pk == mine.pk
    assert _tickets() == [
        {"id": mine.pk, "title": "edited", "state": "draft", "rbac_context": "a"}
    ]
    assert [sent["action"] for sent in ticket_received] == ["UPDATE"]


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
@pytest.mark.parametrize("other", ["stored", "free"])
def test_an_update_naming_another_uuid_key_as_text_is_refused(
    served, ticket_received, key, other
):
    from .models import Ticket

    mine = _mine_ticket()
    victim = Ticket.objects.create(title="secret", rbac_context="b")
    value = str(victim.pk) if other == "stored" else str(uuid.uuid4())
    before = _tickets()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(TICKET, Ticket, mine.pk, {key: value, "title": "edited"})
    _refused(refused.value, key, _CHANGED_KEY_MESSAGE)
    assert _tickets() == before
    assert ticket_received == []


def _create_ticket(values):
    """A user who may create tickets in "a" only creating one from
    `values`, saved as ``Ticket(**values).save()``."""
    from .models import Ticket

    return _own_workflow(TICKET, Ticket).write(
        _request(_creator_in_a(TICKET), "post"),
        instance=None,
        values=values,
        save=_overwriting_create(values, Ticket),
    )


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
@pytest.mark.parametrize("form", ["uuid", "text"])
def test_a_create_naming_a_stored_uuid_key_is_refused(
    served, ticket_received, key, form
):
    # A plain model (no ancestor) with a client-suppliable primary key: the
    # lookup of the model's own row gives the 400 before the save, whose
    # insert would otherwise fail on the unique key (a 500).
    stored = _mine_ticket()
    before = _tickets()
    value = stored.pk if form == "uuid" else str(stored.pk)
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_ticket({key: value, "title": "t", "rbac_context": "a"})
    _refused(refused.value, key, _STORED_KEY_MESSAGE)
    assert _tickets() == before
    assert ticket_received == []


@pytest.mark.django_db
@VERSIONED
@KEY_NAMES
def test_a_create_naming_a_defaulted_key_none_creates(
    served, ticket_received, caplog, key
):
    # A primary key with a default (a UUID's uuid4) given None names no
    # key: Django's save fills the default (get_pk_value_on_save), as for
    # a body whose optional id is None. A fresh row is created, with a
    # generated key, as when the key is left out; nothing is logged.
    from .models import Ticket

    created = _create_ticket({key: None, "title": "t", "rbac_context": "a"})
    assert isinstance(created.pk, uuid.UUID)
    unkeyed = _create_ticket({"title": "u", "rbac_context": "a"})
    assert unkeyed.pk != created.pk
    assert list(Ticket.objects.order_by("title").values("id", "title")) == [
        {"id": created.pk, "title": "t"},
        {"id": unkeyed.pk, "title": "u"},
    ]
    assert [sent["action"] for sent in ticket_received] == ["CREATE", "CREATE"]
    _no_error_logged(caplog)


@pytest.mark.django_db
@VERSIONED
def test_a_save_changing_an_echoed_key_itself_is_still_refused(served, ticket_received):
    # The values echo the stored key as text; the route's save then sets
    # another key itself. The saved object keeps the key the save gave
    # it, so scoped-rbac's PrimaryKeyChanged still refuses it, rolled back.
    from .models import Ticket

    mine = _mine_ticket()
    before = _tickets()
    obj = Ticket.objects.get(pk=mine.pk)
    values = {"id": str(mine.pk), "title": "edited"}

    def save():
        _updater(obj, values)()
        obj.id = uuid.uuid4()
        obj.save()
        return obj

    with pytest.raises(access.PrimaryKeyChanged):
        _own_workflow(TICKET, Ticket).write(
            _request(_updater_in_a(TICKET), "put"),
            instance=obj,
            values=values,
            save=save,
        )
    assert _tickets() == before
    assert ticket_received == []


@pytest.fixture
def any_received():
    """Every ``scrud_post_save`` of a post, clip or digest sent while the
    test runs."""
    from scrud_django.core.signals import scrud_post_save

    sent = []

    def receiver(sender, **kwargs):
        if kwargs.get("resource_type_uri") in (POST, CLIP, DIGEST):
            sent.append(kwargs)

    scrud_post_save.connect(receiver, weak=False, dispatch_uid="test-any-writes")
    yield sent
    scrud_post_save.disconnect(dispatch_uid="test-any-writes")


def _stored_of(model_name):
    """A stored row of the test model `model_name` in "a"."""
    from . import models

    if model_name == "Post":
        return _stored("mine", "a")
    extra = {"code": "mine"} if model_name == "Clip" else {}
    return getattr(models, model_name).objects.create(
        title="mine", rbac_context="a", **extra
    )


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "iri, model_name, key",
    [
        (POST, "Post", "id"),
        (POST, "Post", "pk"),
        (CLIP, "Clip", "id"),
        (CLIP, "Clip", "entry_ptr_id"),
        (DIGEST, "Digest", "memo_id"),
        (DIGEST, "Digest", "memo_ptr_id"),
    ],
)
def test_an_update_naming_a_key_of_the_wrong_type_is_a_400(
    served, post_policy, any_received, iri, model_name, key
):
    # A key value the field cannot take ("abc" for an integer key) is the
    # client's error, the same 400 as a create's, keyed by the name used,
    # refused before the save: not the ValueError (a 500) of the save.
    mine = _stored_of(model_name)
    model = type(mine)
    before = list(model.objects.values())
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(iri, model, mine.pk, {key: "abc", "title": "edited"})
    _refused(refused.value, key, _INVALID_KEY_MESSAGE)
    assert list(model.objects.values()) == before
    assert any_received == []


def _create_as(iri, model, values):
    """A user who may create `iri` in "a" only creating a `model` from
    `values`, saved as ``model(**values).save()``."""
    return _own_workflow(iri, model).write(
        _request(_creator_in_a(iri), "post"),
        instance=None,
        values=values,
        save=_overwriting_create(values, model),
    )


@pytest.mark.django_db
@VERSIONED
@VICTIM_CONTEXTS
@pytest.mark.parametrize("given", ["int", "str"])
def test_a_child_create_naming_pk_with_a_stored_parents_key_is_refused(
    served, clip_received, victim_context, given
):
    # The reproduction. ``pk`` on a clip sets its code and its entry's id
    # (Django's Model.pk setter), so Clip(pk=<an entry's id>).save() saved
    # that entry's row: an entry the creator may not read (in "b"),
    # overwritten and moved to "a", the create accepted. ``pk`` names the
    # entry's key too, which the database assigns: refused before any
    # lookup, nothing written, nothing sent.
    from .models import Clip, Entry

    victim = Entry.objects.create(title="secret", rbac_context=victim_context)
    before = _clips()
    key = victim.pk if given == "int" else str(victim.pk)
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_as(CLIP, Clip, {"pk": key, "title": "pwned", "rbac_context": "a"})
    _refused_as_an_assigned_key(refused.value, "pk")
    assert _clips() == before
    assert clip_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_multiple_inheritance_create_naming_pk_is_refused(served, digest_received):
    # ``pk`` on a digest sets the entry's link (its primary key) and the
    # memo's key: both assigned by the database, refused before any
    # lookup, the stored memo of that key unchanged.
    from .models import Digest, Memo

    victim = Memo.objects.create(memo_id=42, note="secret")
    before = _digests()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_as(
            DIGEST, Digest, {"pk": victim.pk, "note": "pwned", "rbac_context": "a"}
        )
    _refused_as_an_assigned_key(refused.value, "pk")
    assert _digests() == before
    assert digest_received == []


BOOKLET = "tests://Booklet"


@pytest.fixture
def booklet_received():
    """Every ``scrud_post_save`` of a booklet sent while the test runs."""
    yield from _receiving(BOOKLET, "test-booklet-writes")


def _booklets():
    from .models import Booklet, Catalog

    return (
        list(Catalog.objects.order_by("pk").values()),
        list(Booklet.objects.order_by("pk").values("pk", "catalog_ptr_id")),
    )


@pytest.mark.django_db
@VERSIONED
@VICTIM_CONTEXTS
def test_a_child_create_naming_pk_with_a_stored_natural_parent_key_is_refused(
    served, booklet_received, victim_context
):
    # ``pk`` 7 on a booklet sets its code "7" and its catalog's number 7: no
    # booklet has that code, but catalog 7 is stored (in "b", where the
    # creator may not read it, or in "a"). Looked up on the catalog too and
    # refused before the save: the catalog unchanged, nothing sent.
    from .models import Booklet, Catalog

    Catalog.objects.create(number=7, title="secret", rbac_context=victim_context)
    before = _booklets()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_as(BOOKLET, Booklet, {"pk": 7, "title": "pwned", "rbac_context": "a"})
    _refused_as_a_stored_key(refused.value, "pk")
    assert _booklets() == before
    assert booklet_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_child_create_naming_pk_with_free_keys_creates(served, booklet_received):
    from .models import Booklet, Catalog

    created = _create_as(
        BOOKLET, Booklet, {"pk": 7, "title": "mine", "rbac_context": "a"}
    )
    assert created.pk == "7"
    assert list(Booklet.objects.values("code", "catalog_ptr_id")) == [
        {"code": "7", "catalog_ptr_id": 7}
    ]
    assert list(Catalog.objects.values("number", "title")) == [
        {"number": 7, "title": "mine"}
    ]
    assert [sent["action"] for sent in booklet_received] == ["CREATE"]


@pytest.mark.django_db
@VERSIONED
def test_a_child_create_naming_pk_its_parents_key_cannot_take_is_a_400(
    served, booklet_received
):
    # "x" is a booklet code but no catalog number: pk would set both.
    from .models import Booklet

    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_as(BOOKLET, Booklet, {"pk": "x", "title": "t", "rbac_context": "a"})
    _refused(refused.value, "pk", _INVALID_KEY_MESSAGE)
    assert _booklets() == ([], [])
    assert booklet_received == []


def _volume_link(number):
    """A catalog naming `number` through a volume's parent link by its name
    (``catalog_ptr``) whose own primary key is another: a booklet (a
    catalog with a key of its own, `code`) of code "5" and number
    `number`. Django's descriptor sets the link to the target field's
    value (the catalog's number), not the booklet's ``pk``."""
    from .models import Booklet

    return Booklet(code="5", number=number, title="link")


@pytest.mark.django_db
@VERSIONED
def test_an_update_naming_a_link_to_another_parents_key_is_refused(
    served, volume_received
):
    # Volume 5 updated with catalog_ptr a booklet of code "5" (its pk, the
    # volume's key) and number 7: Django's descriptor sets the link to 7,
    # so the save would write catalog 7's row (in "b", where the updater
    # may not read it). The key compared is the one the link takes, 7: the
    # 400 before the save, both rows unchanged, nothing sent.
    from .models import Catalog, Volume

    mine = Volume.objects.create(number=5, title="mine", rbac_context="a")
    Catalog.objects.create(number=7, title="secret", rbac_context="b")
    before = _catalogs()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _update(VOLUME, Volume, mine.pk, {"catalog_ptr": _volume_link(7), "title": "x"})
    _refused(refused.value, "catalog_ptr", _CHANGED_KEY_MESSAGE)
    assert _catalogs() == before
    assert volume_received == []


@pytest.mark.django_db
@VERSIONED
@VICTIM_CONTEXTS
def test_a_create_naming_a_link_to_a_stored_parents_key_is_refused(
    served, volume_received, victim_context
):
    # The same link on a create: the key looked up is the one the link
    # takes (7, stored), not the booklet's pk ("5", free). The 400 before
    # the save (not the 500 after it), the catalog unchanged, nothing sent.
    from .models import Catalog

    Catalog.objects.create(number=7, title="secret", rbac_context=victim_context)
    before = _catalogs()
    with pytest.raises(RequestFieldsInvalidError) as refused:
        _create_volume(
            {"catalog_ptr": _volume_link(7), "title": "pwned", "rbac_context": "a"}
        )
    _refused_as_a_stored_key(refused.value, "catalog_ptr")
    assert _catalogs() == before
    assert volume_received == []


@pytest.mark.django_db
@VERSIONED
def test_a_create_naming_a_link_to_a_free_parents_key_creates(served, volume_received):
    # Catalog 5 is stored, 7 is free: the link takes 7 (not the booklet's
    # pk, "5"), so the volume is created at 7 and its values check out.
    from .models import Catalog, Volume

    Catalog.objects.create(number=5, title="other", rbac_context="b")
    created = _create_volume(
        {"catalog_ptr": _volume_link(7), "title": "mine", "rbac_context": "a"}
    )
    assert created.pk == 7
    assert list(Volume.objects.values_list("pk", flat=True)) == [7]
    assert list(Catalog.objects.order_by("pk").values("number", "title")) == [
        {"number": 5, "title": "other"},
        {"number": 7, "title": "mine"},
    ]
    assert [sent["action"] for sent in volume_received] == ["CREATE"]


#: `tests.versioned_bare_urls`: routes calling ``write`` and ``delete``
#: with nothing resolving the user first (no scrud `entry`).
BARE = pytest.mark.urls("tests.versioned_bare_urls")
#: May read, create, update and delete posts in "a".
WRITES = {**READ, "http.POST": [POST], "http.PUT": [POST], "http.DELETE": [POST]}
JSON = "application/json"


def _writes(client, prefix, post, **headers):
    """A create of a draft in "a", an update of `post`'s title and a
    delete of `post`, through the routes at `prefix`: their responses."""
    created = client.post(
        prefix,
        {"title": "new", "state": "draft", "rbac_context": "a"},
        content_type=JSON,
        headers=headers,
    )
    updated = client.post(
        f"{prefix}{post.pk}/", {"title": "edited"}, content_type=JSON, headers=headers
    )
    deleted = client.delete(f"{prefix}{post.pk}/", headers=headers)
    return created, updated, deleted


def _spy(call):
    """`call` and the list of its calls (each its result), as a route's
    `save` or `delete`."""
    calls = []

    def spied():
        calls.append(call())
        return calls[-1]

    return calls, spied


def _session_request(user, method):
    """A `method` request of the session's `user` with no CSRF token, as a
    hand-written route gets it (`_request` without the test client's
    exemption)."""
    request = getattr(RequestFactory(), method)("/bare/posts/")
    request.user = user
    return request


def _csrf_session(user, token=None):
    """A client enforcing CSRF checks, signed in as `user` (with `token`, its
    CSRF cookie: a request passes the check with the token also in its
    ``X-CSRFToken`` header)."""
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    if token is not None:
        client.cookies["csrftoken"] = token
    return client


@pytest.mark.django_db
@BARE
def test_a_session_users_write_and_delete_without_a_csrf_token_are_refused(
    served, post_policy, received
):
    """A route with no ninja authentication and nothing before ``write``
    and ``delete``: the session's cookie alone never writes (ninja's views
    are CSRF-exempt, so the check is ``resolve_user``'s, theirs). It comes
    first, as DRF's authentication comes before its permissions: a reader
    without the grants is refused by it too."""
    post = _stored("t", "a")
    before = list(_row(post))
    for user in (assign_role(WRITES, "a"), assign_role(READ, "a")):
        for response in _writes(_csrf_session(user), "/bare/posts/", post):
            assert response.status_code == 403, response.content
            assert response.json()["error"] == "permission_denied"
            message = response.json()["message"]
            assert message.startswith("CSRF Failed"), message
    # Called directly, as such a route calls them: refused before the
    # route's save runs (not only by the post-save check, rolled back).
    user = assign_role(WRITES, "a")
    edited = {"title": "edited"}
    for instance, values, save in (
        (
            None,
            {"title": "new", "state": "draft", "rbac_context": "a"},
            lambda: Post.objects.create(title="new", rbac_context="a"),
        ),
        (post, edited, _updater(post, edited)),
    ):
        saves, spied = _spy(save)
        with pytest.raises(access.AccessDenied, match="CSRF Failed"):
            _v0_workflow().write(
                _session_request(user, "post"),
                instance=instance,
                values=values,
                save=spied,
            )
        assert saves == []
    deletes, delete = _spy(lambda: Post.objects.filter(pk=post.pk).delete())
    with pytest.raises(access.AccessDenied, match="CSRF Failed"):
        _v0_workflow().delete(
            _session_request(user, "delete"), instance=post, delete=delete
        )
    assert deletes == []
    assert Post.objects.count() == 1
    assert list(_row(post)) == before
    assert received == []


@pytest.mark.django_db
@BARE
def test_a_session_users_write_and_delete_with_a_csrf_token_are_made(
    served, post_policy, received
):
    post = _stored("t", "a")
    token = _get_new_csrf_string()
    created, updated, deleted = _writes(
        _csrf_session(assign_role(WRITES, "a"), token),
        "/bare/posts/",
        post,
        X_CSRFToken=token,
    )
    assert created.status_code == 201, created.content
    assert updated.status_code == 200, updated.content
    assert updated.json()["title"] == "edited"
    assert deleted.status_code == 204, deleted.content
    assert list(Post.objects.values_list("title", flat=True)) == ["new"]
    assert [sent["action"] for sent in received] == ["CREATE", "UPDATE", "DELETE"]


@pytest.mark.django_db
@BARE
def test_write_and_delete_act_as_the_user_the_route_authenticated(
    served, post_policy, received
):
    """``request.auth`` (a route's ninja authentication), not the
    session's user: a bearer token naming a writer writes, with no CSRF
    token (a header credential), over a session of a reader; one naming
    a reader is refused over a session of a writer."""
    writer = assign_role(WRITES, "a")
    reader = assign_role(READ, "a")
    post = _stored("t", "a")
    before = list(_row(post))
    refused = _writes(
        _csrf_session(writer),
        "/token/posts/",
        post,
        Authorization=f"Bearer {reader.username}",
    )
    for response in refused:
        assert response.status_code == 403, response.content
        assert response.json()["error"] == "permission_denied"
        assert "CSRF" not in response.json()["message"]
    assert Post.objects.count() == 1
    assert list(_row(post)) == before
    assert received == []
    created, updated, deleted = _writes(
        _csrf_session(reader),
        "/token/posts/",
        post,
        Authorization=f"Bearer {writer.username}",
    )
    assert created.status_code == 201, created.content
    assert updated.status_code == 200, updated.content
    assert deleted.status_code == 204, deleted.content
    assert [sent["action"] for sent in received] == ["CREATE", "UPDATE", "DELETE"]
    assert {sent["user"] for sent in received} == {writer}


@pytest.mark.django_db
@BARE
def test_write_and_delete_act_as_the_ninja_user_hooks_user(
    served, post_policy, received
):
    """With ``SCOPED_RBAC["NINJA_USER"]`` set, its user
    (`tests.basic_auth_hook.basic_user`: a Basic credential's), on a route
    with no ninja authentication."""
    writer = assign_role(WRITES, "a")
    post = _stored("t", "a")
    basic = base64.b64encode(f"{writer.username}:test_password".encode()).decode()
    hooked = {**settings.SCOPED_RBAC, "NINJA_USER": "tests.basic_auth_hook.basic_user"}
    with override_settings(SCOPED_RBAC=hooked):
        created, updated, deleted = _writes(
            Client(enforce_csrf_checks=True),
            "/bare/posts/",
            post,
            Authorization=f"Basic {basic}",
        )
    assert created.status_code == 201, created.content
    assert updated.status_code == 200, updated.content
    assert deleted.status_code == 204, deleted.content
    assert {sent["user"] for sent in received} == {writer}


@pytest.mark.django_db
@BARE
def test_an_inactive_user_writes_and_deletes_as_the_anonymous_user(
    served, post_policy, received
):
    """An inactive user (``is_active`` false) holds no grants, however the
    route gives it: authenticated by the route (``request.auth``), or set
    as ``request.user`` (a session's check passed)."""
    inactive = assign_role(WRITES, "a")
    inactive.is_active = False
    inactive.save()
    post = _stored("t", "a")
    before = list(_row(post))
    for response in _writes(
        Client(enforce_csrf_checks=True),
        "/token/posts/",
        post,
        Authorization=f"Bearer {inactive.username}",
    ):
        assert response.status_code == 403, response.content
        assert response.json()["error"] == "permission_denied"
    # Set as request.user, called directly: refused before the route's
    # save or delete runs (not only by the post-save check, rolled back).
    workflow = _v0_workflow()
    values = {"title": "edited"}
    for instance, written, save in (
        (
            None,
            {"title": "new", "state": "draft", "rbac_context": "a"},
            lambda: Post.objects.create(title="new", rbac_context="a"),
        ),
        (post, values, _updater(post, values)),
    ):
        saves, spied = _spy(save)
        with pytest.raises(access.AccessDenied):
            workflow.write(
                _request(inactive, "post"),
                instance=instance,
                values=written,
                save=spied,
            )
        assert saves == []
    deletes, delete = _spy(lambda: Post.objects.filter(pk=post.pk).delete())
    with pytest.raises(access.AccessDenied):
        workflow.delete(_request(inactive, "delete"), instance=post, delete=delete)
    assert deletes == []
    assert Post.objects.count() == 1
    assert list(_row(post)) == before
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_delete_reads_a_copy_of_the_request(served, post_policy, received):
    """``delete`` checks a copy of `request` whose method is ``DELETE``:
    the request the route got keeps its method and carries no user
    ``delete`` resolved."""
    deleter = assign_role(WRITES, "a")
    post = _stored("t", "a")
    request = _request(deleter, "patch")
    _v0_workflow().delete(request, instance=post)
    assert not Post.objects.filter(pk=post.pk).exists()
    assert request.method == "PATCH"
    assert request.user is deleter
    assert not hasattr(request, "_scoped_rbac_ninja_user")
    assert not hasattr(request, "_scoped_rbac_csrf_checked")
    assert [sent["action"] for sent in received] == ["DELETE"]


@pytest.mark.django_db
@VERSIONED
def test_a_body_conditioned_create_is_refused_before_the_save(
    served, post_policy, received
):
    """A create's request-level check (``authorize_write``) reads `values`
    as the body: a POST grant conditioned on the body refuses there, before
    the route's save runs (not only in the post-save check, rolled back),
    and allows another body."""
    creator = assign_role(
        {**READ, "http.POST": {POST: {"condition": 'title != "secret"'}}}, "a"
    )
    workflow = _v0_workflow()
    secret = {"title": "secret", "state": "draft", "rbac_context": "a"}
    saves, save = _spy(lambda: Post.objects.create(**secret))
    with pytest.raises(access.AccessDenied):
        workflow.write(
            _request(creator, "post"), instance=None, values=secret, save=save
        )
    assert saves == []
    assert not Post.objects.exists()
    # The condition is the body's: another title is created.
    allowed = {**secret, "title": "allowed"}
    saves, save = _spy(lambda: Post.objects.create(**allowed))
    created = workflow.write(
        _request(creator, "post"), instance=None, values=allowed, save=save
    )
    assert saves == [created]
    assert list(Post.objects.values_list("title", flat=True)) == ["allowed"]
    assert [sent["action"] for sent in received] == ["CREATE"]
