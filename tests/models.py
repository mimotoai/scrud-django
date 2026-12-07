import uuid

from django.db import models


class Person(models.Model): ...


class Note(models.Model):
    """A model of an adopter's own, served by a ``GenericViewMixin`` view
    (``tests.urls.NoteViewSet``), with an ``rbac_context`` column."""

    text = models.TextField(default="")
    rbac_context = models.CharField(max_length=255, default="")
    etag = models.CharField(max_length=40)
    modified_at = models.DateTimeField()
    # Nullable, so that a queryset may select_related it (an outer join). A
    # model of this unmigrated app: it cannot refer to a migrated one.
    author = models.ForeignKey(Person, null=True, blank=True, on_delete=models.SET_NULL)


class Article(models.Model):
    """A model of an adopter's own, governed by a workflow through
    ``scrud_django.ninja.workflow_check`` (``tests.own_models``)."""

    title = models.CharField(max_length=200, default="")
    state = models.CharField(max_length=20, default="draft")
    rbac_context = models.CharField(max_length=255, default="")


class Post(models.Model):
    """A model of an adopter's own, served by every version of
    ``tests.versioned_urls`` through its own-model router factories
    (`tests.versioned`), each representing it its own way."""

    title = models.CharField(max_length=200, default="")
    body = models.TextField(default="")
    state = models.CharField(max_length=20, default="draft")
    rbac_context = models.CharField(max_length=255, default="")

    def to_cel(self):
        """The fields a grant's condition reads for a saved post: the
        model's, the same whichever version carries the write."""
        return {
            "title": self.title,
            "body": self.body,
            "state": self.state,
            "rbac_context": self.rbac_context,
        }


class Event(models.Model):
    """A model of an adopter's own, governed by a workflow
    (``tests.legacy_events_urls``), with fields a write's values and their
    read-back represent differently: an aware datetime (stored in UTC) and
    a decimal (read back at its scale)."""

    title = models.CharField(max_length=200, default="")
    state = models.CharField(max_length=20, default="draft")
    starts_at = models.DateTimeField(null=True, blank=True)
    price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    rbac_context = models.CharField(max_length=255, default="")


class Checklist(models.Model):
    """A parent whose ``rbac_context`` its items are in
    (``tests.checklists``)."""

    title = models.CharField(max_length=200, default="")
    rbac_context = models.CharField(max_length=255, default="")


class ChecklistItem(models.Model):
    """A model of an adopter's own, governed by a workflow
    (``tests.checklists``) whose contexts are its checklist's: it has no
    ``rbac_context`` of its own."""

    checklist = models.ForeignKey(Checklist, on_delete=models.CASCADE)
    title = models.CharField(max_length=200, default="")
    state = models.CharField(max_length=20, default="draft")


class Tag(models.Model):
    """A model of an adopter's own whose primary key the client chooses (a
    natural key, `slug`), governed by a workflow
    (``tests.test_model_workflow_write``): a checked create of a new key
    inserts it, one naming a stored key is refused."""

    slug = models.CharField(max_length=50, primary_key=True)
    title = models.CharField(max_length=200, default="")
    state = models.CharField(max_length=20, default="draft")
    rbac_context = models.CharField(max_length=255, default="")


class Entry(models.Model):
    """The parent of `Story` (multi-table inheritance), holding the
    ``rbac_context`` a story is in."""

    title = models.CharField(max_length=200, default="")
    state = models.CharField(max_length=20, default="draft")
    rbac_context = models.CharField(max_length=255, default="")


class Story(Entry):
    """A model of an adopter's own inheriting `Entry` (multi-table): its
    primary key is the parent link ``entry_ptr`` (``entry_ptr_id``), whose
    value is the parent's ``id``. A checked create naming any of them for a
    stored entry is refused: saving it would update that entry's row."""

    summary = models.CharField(max_length=200, default="")


class Catalog(models.Model):
    """The parent of `Volume` (multi-table inheritance) with a primary key
    the client chooses (a natural integer key, `number`), holding the
    ``rbac_context`` a volume is in."""

    number = models.IntegerField(primary_key=True)
    title = models.CharField(max_length=200, default="")
    state = models.CharField(max_length=20, default="draft")
    rbac_context = models.CharField(max_length=255, default="")


class Volume(Catalog):
    """A model of an adopter's own inheriting `Catalog` (multi-table): its
    primary key is the parent link ``catalog_ptr`` (``catalog_ptr_id``),
    whose value is the catalog's natural `number`. A checked create naming
    any of them is looked up: refused for a stored catalog, created for a
    new number."""

    summary = models.CharField(max_length=200, default="")


class Clip(Entry):
    """A model of an adopter's own inheriting `Entry` (multi-table) with a
    primary key of its own (a natural key, `code`): the parent link
    ``entry_ptr`` (``entry_ptr_id``) is not its primary key, so changing
    the entry's key (``id``, or the link) changes no primary key of the
    clip. A checked update naming any of them with another entry's key is
    refused: saving it would update that entry's row."""

    code = models.CharField(max_length=20, primary_key=True)
    summary = models.CharField(max_length=200, default="")


class Memo(models.Model):
    """The second parent of `Digest` (multiple multi-table inheritance),
    its primary key named `memo_id` so as not to clash with `Entry`'s
    ``id``."""

    memo_id = models.AutoField(primary_key=True)
    note = models.CharField(max_length=200, default="")


class Digest(Entry, Memo):
    """A model of an adopter's own inheriting `Entry` and `Memo`
    (multi-table): its primary key is the first parent's link
    ``entry_ptr``; the second parent's row is named by ``memo_id`` and by
    the link ``memo_ptr`` (``memo_ptr_id``). A checked update naming
    either with another memo's key is refused: saving it would update that
    memo's row."""


class Booklet(Catalog):
    """A model of an adopter's own inheriting `Catalog` (multi-table) with a
    primary key of its own (a natural key, `code`): ``pk`` sets the
    catalog's natural `number` too (Django's ``Model.pk`` setter), so a
    checked create naming ``pk`` is looked up on the booklet and on the
    catalog."""

    code = models.CharField(max_length=20, primary_key=True)
    summary = models.CharField(max_length=200, default="")


class Ticket(models.Model):
    """A model of an adopter's own whose primary key is a UUID the client
    may supply (a ``default``, which the database does not assign),
    governed by a workflow (``tests.test_model_workflow_write``): a checked
    update echoing the key back as its JSON text is accepted."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    title = models.CharField(max_length=200, default="")
    state = models.CharField(max_length=20, default="draft")
    rbac_context = models.CharField(max_length=255, default="")
