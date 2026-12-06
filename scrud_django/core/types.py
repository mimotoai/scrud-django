"""Per-type hooks declared at registration, honoured by every front end
(``registration.json_resource_type(..., checks=, object_checks=,
content_filter=)``, ``registration.computed_resource_type(..., compute=)``):
the front-end-neutral counterpart of an ``IsAuthorized`` subclass and of a
``ComputedResourceViewSet.compute``.

The authorization hooks (``checks``, ``object_checks``) only refuse: a
type's requirement (`requirement_for`) is its grants (`GrantsLeaf`) **and**
those hooks (`HookLeaf`), so a hook can narrow what the grants allow, never
allow what they refuse. The write hooks (``prepare_write``,
``around_save``, ``after_write``, ``before_destroy``, ``after_destroy``)
and ``methods`` are a type's own write behaviour, which
`scrud_django.core.writes` runs, and the read hooks (``list_rows``,
``read_view``) its own read behaviour, which `scrud_django.core.lists` and
`scrud_django.core.resources` run: they authorize nothing, and make no
`HookLeaf` (`has_hooks`).

A type's API route may hold authorization the core never asks (a custom
``viewset_class``, whose ``IsAuthorized`` subclasses and ``&``, ``|`` and
``~`` compositions only DRF applies, or a view routed by hand): the
builders the core trusts mark the views they build (`mark_route`), and a
front end that reads through the core alone (the UI app) refuses a type
whose route's view is not marked as the core's (`drf_only_authorization`)
unless it declares its rules as ``checks`` and ``object_checks``, or that
the core's checks are complete for it (``ui_authorization="core"``).
"""

import collections
import contextvars
import dataclasses
import decimal
import functools
import gc
import importlib
import logging
import struct
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import (
    FunctionType,
    GetSetDescriptorType,
    MappingProxyType,
    MemberDescriptorType,
    MethodType,
    SimpleNamespace,
)
from typing import Any, Protocol

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.functional import LazyObject, SimpleLazyObject, empty
from scoped_rbac import access
from scoped_rbac.rbac_contexts import DEFAULT_CONTEXT

from scrud_django.core.authz import content_of, resource_contexts
from scrud_django.core.requirements import (
    GrantsLeaf,
    Leaf,
    Requirement,
    register_stored_contexts_leaf,
)
from scrud_django.core.urls import ROUTE_KINDS
from scrud_django.core.versions import check_version_label, serving_label
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource


class Check(Protocol):
    """A request or post-save check: allows a write in `context` only by
    returning ``True``."""

    def __call__(self, request, resource_type, body: Mapping, context: str) -> bool: ...


class ObjectCheck(Protocol):
    """An object check: allows a resource's content only by returning
    ``True``."""

    def __call__(self, request, resource_type, obj: Mapping) -> bool: ...


class Compute(Protocol):
    """A computed type's content for `key`."""

    def __call__(self, request, key: str) -> Mapping: ...


class PrepareWrite(Protocol):
    """A write's body as it is validated and saved: given the body, it
    returns it, completed; a ``ScrudException`` (or an
    ``access.AccessDenied``) refuses the write. The core gives it a copy of
    the body; the DRF views give it ``request.data`` itself, which they then
    validate and save: a hook must change the body it is given in place and
    return that very object (the DRF views refuse any other with
    ``TypeError``)."""

    def __call__(
        self,
        request,
        resource_type,
        body: Any,
        *,
        instance: Resource | None,
        using: str,
    ) -> Any: ...


class AroundSave(Protocol):
    """The save of a write, wrapped: calls `save` (once) and returns what it
    returned."""

    def __call__(
        self,
        request,
        resource_type,
        save: Callable[[], Resource | None],
        *,
        instance: Resource | None,
        using: str,
    ) -> Resource | None: ...


class AfterWrite(Protocol):
    """What follows a saved write in its transaction (`save_checked`), given
    the resource the save wrote (which it may change): a mapping it returns
    is the write's answered content (``None``: the saved content)."""

    def __call__(
        self, request, resource_type, saved: Resource, *, created: bool, using: str
    ) -> Mapping | None: ...


class DestroyHook(Protocol):
    """What precedes (refusing it) or follows a delete in its transaction."""

    def __call__(
        self, request, resource_type, instance: Resource, *, using: str
    ) -> None: ...


class ListRows(Protocol):
    """The rows a type's list shows, given those the requester may list."""

    def __call__(self, request, resource_type, queryset, *, html: bool) -> Any: ...


class ReadView(Protocol):
    """The content and ETag (unquoted) a reader of a resource gets."""

    def __call__(
        self, request, resource_type, obj: Resource
    ) -> tuple[Mapping, str]: ...


# What ``TypeOptions.ui_authorization`` declares: the core's checks are
# complete for the type.
CORE_AUTHORIZATION = "core"

# The write hooks of `TypeOptions`, each a callable or ``None``.
WRITE_HOOKS = (
    "prepare_write",
    "around_save",
    "after_write",
    "before_destroy",
    "after_destroy",
)

# The read hooks of `TypeOptions`, each a callable or ``None``.
READ_HOOKS = ("list_rows", "read_view")


@dataclass(frozen=True)
class TypeOptions:
    """A type's hooks, as registered:

    - ``checks``: ``(request, resource_type, body: Mapping, context: str) ->
      bool``, each asked of a write in each context it writes (the request
      check), of the stored resource of a PUT, PATCH or DELETE in each of its
      contexts (the object check: a write acts where the resource is, so a
      refused context can be neither deleted from nor moved out of), of a
      saved resource in each of its contexts (the post-save check) and of a
      workflow transition in each context it is authorized in (``narrow``):
      the counterpart of ``has_context_permission``;
    - ``object_checks``: ``(request, resource_type, obj: Mapping) -> bool``,
      each asked of a resource's content wherever its object is checked (the
      detail route, a list, the post-save check): the counterpart of
      ``has_object_permission``; a refused read hides the resource (404);
    - ``content_filter``: a list filters on its query parameters
      (``scrud_django.drf.filters.ResourceContentFilter`` on DRF);
    - ``compute``: ``(request, key: str) -> Mapping``, a computed type's
      content for `key`;

    and its write behaviour, which `scrud_django.core.writes` runs (no
    authorization hooks: `has_hooks` does not count them):

    - ``prepare_write``: ``(request, resource_type, body, *, instance,
      using) -> body``, given a copy of a create's (`instance` ``None``) or
      update's body once the request and object checks passed, before the
      body is validated (its JSON Schema, the workflow check): it returns
      the body that is validated and saved, and refuses with a
      ``ScrudException`` (or ``access.AccessDenied``);
    - ``around_save``: ``(request, resource_type, save, *, instance, using)
      -> Resource``, the save wrapped, inside `save_checked`'s transaction;
    - ``after_write``: ``(request, resource_type, saved, *, created, using)
      -> Mapping | None``, run by `save_checked` in the save's transaction
      once the saved resource passed its post-save check: a mapping
      returned is the content answered (`answered_content`);
    - ``before_destroy`` and ``after_destroy``: ``(request, resource_type,
      instance, *, using) -> None``, run by `destroy` before the delete (a
      refusal raises) and after it;
    - ``methods``: the HTTP methods the type's routes serve, ``None`` for
      all (`scrud_django.core.resources.served_methods`); `create`,
      `update` and `destroy` refuse a write by another (405);

    and its read behaviour (no authorization hooks either: the grants and
    the object checks have decided what the requester may read before
    them):

    - ``list_rows``: ``(request, resource_type, queryset, *, html) ->
      QuerySet``, the rows the type's list shows, given those the requester
      may list (`scrud_django.core.lists.list_queryset`, before its content
      filter and order); `html` says whether the list is asked for as HTML;
    - ``read_view``: ``(request, resource_type, obj) -> (content, etag)``,
      the content and ETag (unquoted) a reader of `obj` gets, in place of
      its stored ones (`scrud_django.core.resources.item_read`, a list's
      envelopes and ETag).

    The hooks of one write share `scrud_django.core.writes.hook_state`.

    And a declaration, which authorizes nothing either:

    - ``ui_authorization``: ``"core"`` (`CORE_AUTHORIZATION`) declares that
      the core's checks (the type's grants and its ``checks`` and
      ``object_checks``) are complete for it, though its DRF route holds
      authorization of its own (`drf_only_authorization`): the UI then
      serves it; ``None`` (the default) declares nothing."""

    checks: tuple[Check, ...] = ()
    object_checks: tuple[ObjectCheck, ...] = ()
    content_filter: bool = False
    compute: Compute | None = None
    prepare_write: PrepareWrite | None = None
    around_save: AroundSave | None = None
    after_write: AfterWrite | None = None
    before_destroy: DestroyHook | None = None
    after_destroy: DestroyHook | None = None
    methods: frozenset[str] | None = None
    list_rows: ListRows | None = None
    read_view: ReadView | None = None
    ui_authorization: str | None = None

    def __post_init__(self):
        # Any sequence given is kept as a tuple of the same hook objects
        # (their identity is how registrations are compared).
        for name in ("checks", "object_checks"):
            hooks = tuple(getattr(self, name))
            for hook in hooks:
                if not callable(hook):
                    raise TypeError(f"TypeOptions.{name}: {hook!r} is not callable")
            object.__setattr__(self, name, hooks)
        for name in ("compute", *WRITE_HOOKS, *READ_HOOKS):
            hook = getattr(self, name)
            if hook is not None and not callable(hook):
                raise TypeError(f"TypeOptions.{name}: {hook!r} is not callable")
        if self.methods is not None:
            if isinstance(self.methods, str) or not all(
                isinstance(method, str) for method in self.methods
            ):
                raise TypeError(
                    f"TypeOptions.methods: {self.methods!r} is not a set of "
                    "method names"
                )
            object.__setattr__(
                self, "methods", frozenset(method.upper() for method in self.methods)
            )
        if self.ui_authorization not in (None, CORE_AUTHORIZATION):
            raise ValueError(
                f"TypeOptions.ui_authorization: {self.ui_authorization!r} is "
                f"neither None nor {CORE_AUTHORIZATION!r}"
            )


# The methods whose body the request check reads (the scrud views' own
# ``BODY_METHODS``).
BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})

# The methods that write nothing (DRF's ``SAFE_METHODS``): their object
# check asks the object checks alone.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_OPTIONS: dict[str, TypeOptions] = {}
_SLUG_IRIS: dict[str, str] = {}
_IRI_SLUGS: dict[str, set[str]] = {}
# What an API version registered (`register_type_options` with a
# `label`), in registration order: the options of each (label, IRI), the
# IRI of each (label, slug) and the slug of each (label, IRI), one per
# IRI within a version (``scrud_django.E015``). The unversioned registries
# above hold none of it.
_VERSIONED_OPTIONS: dict[tuple[str, str], TypeOptions] = {}
_VERSIONED_SLUG_IRIS: dict[tuple[str, str], str] = {}
_VERSIONED_IRI_SLUGS: dict[tuple[str, str], str] = {}
# The slugs of the types registered in this process (`note_type_slug`).
_TYPE_SLUGS: set[str] = set()
_OPTIONS_LOCK = threading.RLock()
_LOAD_LOCK = threading.Lock()
_loaded = False
_loading_thread: int | None = None

logger = logging.getLogger(__name__)

_EMPTY = object()


def _cells(hook):
    cells = []
    for cell in getattr(hook, "__closure__", None) or ():
        try:
            cells.append(cell.cell_contents)
        except ValueError:
            cells.append(_EMPTY)
    return cells


# The types `_same_value` compares by what they hold, read through the base
# type; a subclass of one (or of ``SimpleNamespace``) is also compared by
# its instance state, and by its own ``==`` when that is not its base
# type's (`_base_equality`).
_STRUCTURAL = (
    tuple,
    list,
    frozenset,
    set,
    dict,
    collections.deque,
    collections.ChainMap,
    float,
    complex,
    decimal.Decimal,
    int,
    str,
    bytes,
)
# The classes a subclass of which is compared without their ``==`` when it
# does not define its own (`_base_equality`), but for those of
# `_EQUAL_THROUGH_METHODS`.
_LOOKED_INSIDE = frozenset({*_STRUCTURAL, SimpleNamespace})
# The classes of `_LOOKED_INSIDE` whose ``==`` reads a value through
# methods a subclass may override (a ``deque``'s iterates it, a
# ``ChainMap``'s is ``Mapping``'s, over its items), which may read state
# held outside it: a subclass of one is always compared by its ``==`` too.
_EQUAL_THROUGH_METHODS = frozenset({collections.deque, collections.ChainMap})
# The classes compared without their own ``==``, and but for those of
# `_STATEFUL` without their instance state.
_EXACT = frozenset(_STRUCTURAL) | {bool, collections.defaultdict, SimpleNamespace}
# The classes compared by their instance state though not subclasses: a
# ``SimpleNamespace`` is its ``__dict__``, and a ``ChainMap`` keeps its
# ``maps``, and whatever is set on it (a ``__missing__`` its ``[]`` calls,
# a ``get``), in its own.
_STATEFUL = (SimpleNamespace, collections.ChainMap)
# The classes of mapping a mapping proxy is compared over.
_PROXIED = frozenset(
    {dict, collections.OrderedDict, collections.defaultdict, collections.ChainMap}
)


class _SamePairs:
    """The pairs of values one outermost `_same_value` call found the same,
    by their ids, holding both values (`pairs`); only completed comparisons
    that answered the same are remembered. `open` while that call is under
    way: a context copied during it (``contextvars.copy_context()`` in an
    ``__eq__``) keeps the holder, which once closed (its pairs dropped)
    stands for no comparison under way, so a call run in that copy later
    starts afresh rather than trusting pairs that may have changed since."""

    __slots__ = ("pairs", "open")

    def __init__(self):
        self.pairs: dict = {}
        self.open = True

    def close(self) -> None:
        self.open = False
        self.pairs = {}


# The `_SamePairs` of the outermost `_same_value` call under way in this
# context (thread or task); ``None``, or a closed one, outside a call.
_SAME_PAIRS: contextvars.ContextVar[_SamePairs | None] = contextvars.ContextVar(
    "_SAME_PAIRS", default=None
)


def _same_value(old, new) -> bool:
    """Whether two values are the same, compared type-strictly: ``1`` is not
    ``True``, ``0`` is not ``0.0``, ``-0.0`` is not ``0.0``, a ``frozenset``
    is not a ``set``, though ``==`` calls them equal. Values of two types
    are not the same (nor is a value of a class defined again: the class is
    new), and a value is classified by its own type, not by the
    ``__class__`` it answers. The release notes' entry "Hooks are compared
    type-strictly" lists what it looks inside and how.

    A set or a dict is compared from both sides: as many elements or keys,
    each of either with a type-strict partner in the other. A dataclass, a
    ``SimpleNamespace``, a ``ChainMap`` and a subclass of a type it looks
    inside are also compared by their instance state (`_same_state`: their
    ``vars()`` and slot values, read through the descriptors the classes
    of their MRO define for themselves, not through a ``__getattribute__``
    of their own, a ``functools.partial`` base's function, arguments and
    keywords included, and what a built-in base holds beyond those, a
    ``bytearray``'s, ``array.array``'s or ``datetime.date``'s, compared by
    that base's own ``__eq__`` called directly and its getset descriptors,
    `_same_layout`). State a class hides from those reads in a way they
    find (a ``__dict__`` property, a slot whose descriptor is gone, a
    layout no descriptor reads, `_hides_state`; a built-in base without an
    ``__eq__`` of its own, an exception's or ``io.FileIO``'s) is not the
    same; state held elsewhere (outside
    the object, in a function's ``__globals__``) or hidden by a metaclass
    (one whose ``__eq__`` calls two classes equal, so that a classmethod
    bound to either is one hook; one whose ``__getattribute__`` hides
    ``__dataclass_fields__``) is not compared (follow-up
    ``same-value-equality-fallback``). A Django lazy object (a
    ``LazyObject``, such as ``SimpleLazyObject``) is compared by the value
    it wraps, read from its instance dict and set up first through its
    class's ``_setup`` if it is not yet (`_lazy_wrapped`), by its instance
    state but its setup function, and by its own ``==`` when a class of
    its MRO other than Django's ``LazyObject`` and ``SimpleLazyObject``
    defines one (`_same_lazy`); one whose class redefines how it reads
    what it wraps (a class of its MRO other than those two defining
    ``_wrapped``, ``_setupfunc``, ``__getattribute__`` or ``__getattr__``)
    is the same as no other. A mapping proxy
    is compared by the mapping it wraps, found through CPython's garbage
    collector (`_proxied`): on another implementation no proxy is the
    same.

    It fails closed: an ``Exception`` while comparing (an ``==`` that
    raises, a ``RecursionError`` from two distinct values each referring
    to itself) means not the same, and it raises no ``Exception``. Any
    other value, a plain class with its own ``__eq__`` for one, is compared
    with ``==``, so ``1`` against ``True`` inside it is not caught, nor is
    state its ``__eq__`` does not read (follow-up
    ``same-value-equality-fallback``).

    A subclass of a type it looks inside whose ``__eq__`` is that type's
    own (`_base_equality`: a ``namedtuple``; not a ``deque`` or
    ``ChainMap`` subclass, whose type's ``==`` reads through methods it may
    override) is compared without it, by what it holds, read through that
    type, and by its instance state; a NaN built again inside one, or a
    ``float`` subclass's, is then the same. A class's own ``__eq__`` of any
    other kind (a ``Counter``'s, a dataclass's) is called.

    Within one call, a pair of values found the same is not compared again
    (`_SAME_PAIRS`), so nested and shared values (a dataclass's fields and
    its instance state, which hold the same values; a tuple holding one
    value twice) are compared once per distinct pair, not once per path to
    it; the cost of an own ``==`` it calls is the value's (follow-up
    ``same-value-own-eq-cost``). A pair still being compared is not taken
    as the same, so two distinct values each referring to itself stay not
    the same. What a call remembers ends with it, in a context copied
    during it too (`_SamePairs`)."""
    memo = _SAME_PAIRS.get()
    if memo is None or not memo.open:
        # The outermost call: it remembers for the nested ones.
        memo = _SamePairs()
        token = _SAME_PAIRS.set(memo)
        try:
            return _same_value(old, new)
        finally:
            memo.close()
            _SAME_PAIRS.reset(token)
    pairs = memo.pairs
    key = (id(old), id(new))
    if key in pairs:
        return True
    try:
        same = _same(old, new)
    except Exception:  # an exotic __eq__, a value referring to itself
        return False
    if same:
        # Both values are held until the outermost call returns, so that
        # neither id is reused (by a value built on the fly) while remembered.
        pairs[key] = (old, new)
    return same


def _same(old, new) -> bool:
    if old is new:
        return True
    if type(old) is not type(new):
        return False
    cls = type(old)  # classified by its own type, not its `__class__`
    if cls is MappingProxyType:
        old_mapping, new_mapping = _proxied(old), _proxied(new)
        return (
            type(old_mapping) is type(new_mapping)
            and type(old_mapping) in _PROXIED
            and _same_value(old_mapping, new_mapping)
        )
    if issubclass(cls, LazyObject):
        return _same_lazy(old, new)
    dataclass = dataclasses.is_dataclass(cls) and not issubclass(cls, type)
    subclass = issubclass(cls, (*_STRUCTURAL, SimpleNamespace)) and cls not in _EXACT
    inherited = subclass and _base_equality(cls)
    if dataclass or subclass:
        # Its own equality (but its base type's), every field, then its
        # instance state (below).
        if not inherited and not _equal(old, new):
            return False
        if dataclass and not all(
            _same_value(_field(old, f.name), _field(new, f.name))
            for f in dataclasses.fields(old)
        ):
            return False
    if dataclass or subclass or issubclass(cls, _STATEFUL):
        if not _same_state(old, new, skipped=_HELD_BY_SAME):
            return False
        if not issubclass(cls, _STRUCTURAL):
            return True
        # A subclass of a structural type: what its base type holds too.
    return _same_held(old, new)


# Class attributes through which a class answers attribute reads (the ones
# its base type's ``==`` could make) otherwise than from its instance state.
_ATTRIBUTE_HOOKS = ("__getattribute__", "__getattr__", "__class__")


def _hooks_attribute_reads(cls) -> bool:
    """Whether a class of `cls`'s MRO defines its own ``__getattribute__``,
    ``__getattr__`` or ``__class__``: but ``object`` and the types
    `_same_value` looks inside (`_LOOKED_INSIDE`), whose own are the
    generic ones."""
    return any(
        name in _CLASS_DICT(base)
        for base in _CLASS_MRO(cls)
        if base is not object and base not in _LOOKED_INSIDE
        for name in _ATTRIBUTE_HOOKS
    )


# The classes whose ``__eq__`` a Django lazy object's class may have from
# them without its own being called (`_same_lazy`): ``LazyObject``'s
# compares the wrapped values, which `_same_lazy` compares itself.
_LAZY_EQUALITIES = frozenset({LazyObject, SimpleLazyObject, object})
# The instance dict entries `_same_lazy` leaves out of a lazy object's
# instance state: the wrapped value, compared by itself, and the setup
# function, which the wrapped value decides (built again, it is another
# function).
_LAZY_ENTRIES = frozenset({"_wrapped", "_setupfunc"})
# The class attributes through which a lazy object's class may make its
# proxy read something else than its instance dict's ``_wrapped``, the
# value `_same_lazy` compares (`_redefines_lazy_reads`).
_LAZY_READS = ("_wrapped", "_setupfunc", "__getattribute__", "__getattr__")


def _redefines_lazy_reads(cls) -> bool:
    """Whether a class of `cls`'s MRO but Django's ``LazyObject`` and
    ``SimpleLazyObject`` (and ``object``) defines ``_wrapped``,
    ``_setupfunc``, ``__getattribute__`` or ``__getattr__`` in its own
    dict: its proxy may then read another value than the one its instance
    dict wraps (a ``_wrapped`` property calling the setup function afresh,
    say)."""
    return any(
        name in _CLASS_DICT(base)
        for base in _CLASS_MRO(cls)
        if base not in _LAZY_EQUALITIES
        for name in _LAZY_READS
    )


def _same_lazy(old, new) -> bool:
    """Whether two distinct Django lazy objects of one class are the same:
    never when their class redefines how they read what they wrap
    (`_redefines_lazy_reads`: fail closed, even built again alike); else
    when the values they wrap (`_lazy_wrapped`, set up if they are not yet)
    are the same; so is their instance state (`_same_state`, without the
    ``_wrapped`` and ``_setupfunc`` entries of their instance dict); and
    they are equal by their own ``==`` when a class of their MRO but
    Django's ``LazyObject`` and ``SimpleLazyObject`` defines ``__eq__``."""
    if _redefines_lazy_reads(type(old)):
        return False
    old_wrapped, new_wrapped = _lazy_wrapped(old), _lazy_wrapped(new)
    if old_wrapped is _EMPTY or new_wrapped is _EMPTY:
        return False
    own_equality = any(
        "__eq__" in _CLASS_DICT(base)
        for base in _CLASS_MRO(type(old))
        if base not in _LAZY_EQUALITIES
    )
    if own_equality and not _equal(old, new):
        return False
    return _same_value(old_wrapped, new_wrapped) and _same_state(
        old, new, without=_LAZY_ENTRIES
    )


def _lazy_wrapped(value):
    """The value a Django lazy object wraps, read from its instance dict's
    ``_wrapped`` (not through the object, whose reads are proxied), set up
    first through the ``_setup`` its class defines (found in its MRO, not
    read through the object) when it is not yet: ``_EMPTY`` when it has no
    instance dict, no ``_wrapped`` there or none once set up. An exception
    while it is set up propagates."""
    state = _instance_dict(value)
    if type(state) is not dict:
        return _EMPTY
    if state.get("_wrapped", _EMPTY) is empty:
        cls = type(value)
        setup = next(
            _CLASS_DICT(base)["_setup"]
            for base in _CLASS_MRO(cls)
            if "_setup" in _CLASS_DICT(base)
        )
        type(setup).__get__(setup, value, cls)()
    wrapped = state.get("_wrapped", _EMPTY)
    return _EMPTY if wrapped is empty else wrapped


def _base_equality(cls) -> bool:
    """Whether the ``__eq__`` that applies to `cls`, a subclass of a type
    `_same_value` looks inside, is that type's own, read past any
    metaclass: no class of its MRO before the first of those types (or
    ``SimpleNamespace``) defines ``__eq__`` itself. Not when that type's
    ``==`` reads through methods a subclass may override
    (`_EQUAL_THROUGH_METHODS`: a ``deque`` or ``ChainMap``), nor when it
    hooks attribute reads (`_hooks_attribute_reads`)."""
    if _hooks_attribute_reads(cls):
        return False
    for base in _CLASS_MRO(cls):
        if base in _LOOKED_INSIDE:
            return base not in _EQUAL_THROUGH_METHODS
        if "__eq__" in _CLASS_DICT(base):
            return False
    return False


def _same_held(old, new) -> bool:
    """Whether two values of one type hold the same, read through their
    base type (never a subclass's own ``__iter__``, ``items``, ...) and
    classified by their own type (not their ``__class__``)."""
    cls = type(old)
    if issubclass(cls, tuple):
        return _same_items(tuple(tuple.__iter__(old)), tuple(tuple.__iter__(new)))
    if issubclass(cls, list):
        return _same_items(list(list.__iter__(old)), list(list.__iter__(new)))
    if issubclass(cls, collections.deque):
        maxlen, items = collections.deque.maxlen.__get__, collections.deque.__iter__
        return maxlen(old) == maxlen(new) and _same_items(
            list(items(old)), list(items(new))
        )
    if issubclass(cls, frozenset | set):
        items = set.__iter__ if issubclass(cls, set) else frozenset.__iter__
        old_items, new_items = list(items(old)), list(items(new))
        return (
            len(old_items) == len(new_items)
            and _partnered(old_items, new_items)
            and _partnered(new_items, old_items)
        )
    if issubclass(cls, dict):
        return _same_entries(list(dict.items(old)), list(dict.items(new))) and (
            not issubclass(cls, collections.defaultdict)
            or _same_factory(_factory(old), _factory(new))
        )
    if issubclass(cls, collections.ChainMap):
        return _same_value(old.maps, new.maps)
    if issubclass(cls, range | slice):
        return _same_items(
            (old.start, old.stop, old.step), (new.start, new.stop, new.step)
        )
    if issubclass(cls, decimal.Decimal):
        return decimal.Decimal.as_tuple(old) == decimal.Decimal.as_tuple(new)
    if issubclass(cls, complex):
        return _complex_bytes(old) == _complex_bytes(new)
    if issubclass(cls, float):
        return struct.pack("<d", old) == struct.pack("<d", new)
    for base in (int, str, bytes):
        if issubclass(cls, base):
            return base.__eq__(old, new) is True
    return bool(old == new)


def _complex_bytes(value) -> bytes:
    return struct.pack("<dd", complex.real.__get__(value), complex.imag.__get__(value))


def _factory(value):
    return collections.defaultdict.default_factory.__get__(value)


def _proxied(proxy):
    """The mapping a mapping proxy wraps, else ``_EMPTY``. The mapping, not
    the proxy's ``copy()``, which is the mapping's own: ``dict.copy()`` of a
    dict subclass is a plain ``dict``, without its class's ``__missing__``.
    Python has no API for it: on CPython a ``mappingproxy`` traverses its
    mapping alone, so that is its one referent (``gc.get_referents``); on
    another implementation, or with another count of referents, none is
    found, and the proxy is not the same as any other (fail closed)."""
    if sys.implementation.name != "cpython":
        return _EMPTY
    referents = gc.get_referents(proxy)
    return referents[0] if len(referents) == 1 else _EMPTY


# What `_instance_dict` or `_slot_values` answers for state a class hides
# from it (a ``__dict__`` property, a slot whose descriptor is gone): with
# it, `_same_state` answers not the same.
_UNREADABLE = object()
# A class's own attributes and bases, read past any metaclass of its own.
_CLASS_DICT = type.__dict__["__dict__"].__get__
_CLASS_MRO = type.__dict__["__mro__"].__get__
_CLASS_NAME = type.__dict__["__name__"].__get__
_DICT_OFFSET = type.__dict__["__dictoffset__"].__get__
_WEAKREF_OFFSET = type.__dict__["__weakrefoffset__"].__get__
_BASIC_SIZE = type.__dict__["__basicsize__"].__get__
_ITEM_SIZE = type.__dict__["__itemsize__"].__get__
_LAYOUT_BASE = type.__dict__["__base__"].__get__
_TYPE_FLAGS = type.__dict__["__flags__"].__get__
_POINTER_SIZE = struct.calcsize("P")
# ``Py_TPFLAGS_HEAPTYPE`` and ``Py_TPFLAGS_IMMUTABLETYPE`` (a class a
# ``class`` statement makes has the first and never the second), and
# ``Py_TPFLAGS_MANAGED_DICT`` (an instance dict kept outside the layout,
# CPython 3.11 on).
_HEAP_TYPE, _IMMUTABLE_TYPE, _MANAGED_DICT = 1 << 9, 1 << 8, 1 << 4
_STATE_DESCRIPTORS = (GetSetDescriptorType, MemberDescriptorType)
# Built-in classes whose own member descriptors hold their state, which
# `_same` or `_same_factory` compares otherwise (a complex's parts, a
# namespace's dict, a partial's function and arguments, a factory, a
# range's or slice's bounds): `_same_state` skips them unless told
# otherwise.
_HELD_MEMBERS = frozenset(
    {
        complex,
        SimpleNamespace,
        functools.partial,
        collections.defaultdict,
        range,
        slice,
    }
)
# The classes of `_HELD_MEMBERS` whose members `_same` compares otherwise
# for a value whose MRO holds them: not ``functools.partial``, whose
# members it reads as instance state (only `_same_factory` compares a
# partial's function and arguments otherwise).
_HELD_BY_SAME = _HELD_MEMBERS - {functools.partial}
# The classes `_hides_state` takes to hide nothing: ``object``, the types
# `_same_value` looks inside (it reads what they hold through the type)
# and those of `_HELD_MEMBERS` (their members hold their state).
_READ_LAYOUTS = frozenset({object, *_LOOKED_INSIDE, *_HELD_MEMBERS})


def _same_state(old, new, *, skipped=_HELD_MEMBERS, without=frozenset()) -> bool:
    """Whether two objects of one class have the same instance state: their
    ``vars()`` (when they have a ``__dict__``, but its entries named in
    `without`) and their slot values (an unset slot only against an unset
    one), read through the descriptors the classes of their MRO define for
    themselves (`_instance_dict`, `_slot_values`, but the members of the
    `skipped` classes of `_HELD_MEMBERS`, which the caller compares
    otherwise), and what their layout holds beyond those
    (`_same_layout`). State a class hides from
    those reads in a way they find (a ``__dict__`` property, a slot whose
    descriptor is gone or renamed, a layout no descriptor reads, a
    built-in base without an ``__eq__`` of its own) is not the same; state
    held elsewhere (outside the object) is not compared."""
    old_state = [_without(_instance_dict(old), without), *_slot_values(old, skipped)]
    new_state = [_without(_instance_dict(new), without), *_slot_values(new, skipped)]
    if any(value is _UNREADABLE for value in (*old_state, *new_state)):
        return False
    return _same_items(old_state, new_state) and _same_layout(old, new)


def _without(state, names):
    """An instance dict without the entries `names`; `state` itself when
    it is no dict (``_EMPTY``, ``_UNREADABLE``) or there are none."""
    if not names or type(state) is not dict:
        return state
    return {name: value for name, value in state.items() if name not in names}


def _same_layout(old, new) -> bool:
    """Whether what two objects of one class hold in their layout beyond
    what their descriptors read is the same. Each class of their MRO whose
    layout holds more (`_hides_state`) must be built in (a static type, or
    one flagged ``Py_TPFLAGS_IMMUTABLETYPE``, which a class a ``class``
    statement makes never is), the first of them must define its own
    ``__eq__``, and no class before it in the MRO may define
    ``__buffer__`` (through which a ``bytearray``'s ``==`` reads it): they
    are then compared by that ``__eq__`` called directly
    (``base.__eq__(old, new) is True``, whatever ``==`` a subclass
    defines) and by the values the getset descriptors those classes define
    for themselves answer (but ``__dict__`` and ``__weakref__``: a
    ``datetime``'s ``tzinfo`` and ``fold``, an ``array``'s ``typecode``).
    Otherwise (a slot of a ``class`` statement's class that no descriptor
    reads, a built-in class without an ``__eq__`` of its own, such as
    ``BaseException`` or ``io.FileIO``) they are not the same."""
    mro = _CLASS_MRO(type(old))
    hiding = [base for base in mro if _hides_state(base)]
    if not hiding:
        return True
    if not all(
        _TYPE_FLAGS(base) & _IMMUTABLE_TYPE or not _TYPE_FLAGS(base) & _HEAP_TYPE
        for base in hiding
    ) or any("__buffer__" in _CLASS_DICT(base) for base in mro[: mro.index(hiding[0])]):
        return False
    equal = _CLASS_DICT(hiding[0]).get("__eq__")
    if equal is None or equal(old, new) is not True:
        return False
    return _same_items(_getset_values(old, hiding), _getset_values(new, hiding))


def _hides_state(cls) -> bool:
    """Whether instances of `cls` hold state in the part of their layout
    `cls` adds that no descriptor of its own reads: that part
    (``__basicsize__`` past its layout base's, ``__base__``) is larger than
    a pointer for the ``__dict__`` and ``__weakref__`` it adds there (a
    dict or weakref list its layout base has not, not managed outside the
    layout) and, only when its own ``__slots__`` names exactly its own
    member descriptors, for each of those (a ``class`` statement's slots
    each hold an object pointer); or `cls` makes its instances of variable
    size (``__itemsize__``). A class `_same_value` reads otherwise
    (`_READ_LAYOUTS`) hides none. The layout CPython 3.11 to 3.13 give a
    class a ``class`` statement makes is its base's, its slots and the
    ``__dict__`` and ``__weakref__`` it adds, so such a class hides state
    only when a slot's descriptor is gone (or ``__slots__`` reassigned);
    a built-in class that adds anything to its layout but a ``__dict__``
    or ``__weakref__`` (a ``bytearray``, ``array.array``, ``datetime.date``
    or ``timedelta``, ``io.FileIO``, whose members do not cover it all)
    hides it."""
    base = _LAYOUT_BASE(cls)
    if base is None or cls in _READ_LAYOUTS:
        return False
    start = _BASIC_SIZE(base)
    attributes = _CLASS_DICT(cls)
    members = set()
    if "__slots__" in attributes:
        found_members = {
            name
            for name, found in attributes.items()
            if type(found) is MemberDescriptorType and found.__objclass__ is cls
        }
        if _declared_slots(cls, attributes["__slots__"]) == found_members:
            members = found_members
    placed = bool(
        _DICT_OFFSET(cls)
        and not _DICT_OFFSET(base)
        and not _TYPE_FLAGS(cls) & _MANAGED_DICT
    ) + bool(_WEAKREF_OFFSET(cls) > 0 and not _WEAKREF_OFFSET(base))
    return _BASIC_SIZE(cls) - start > (len(members) + placed) * _POINTER_SIZE or bool(
        _ITEM_SIZE(cls) and not _ITEM_SIZE(base)
    )


def _getset_values(value, classes) -> list:
    """The values the getset descriptors each of `classes` defines for
    itself answer for `value`, by name, but ``__dict__`` and
    ``__weakref__``."""
    values = []
    for cls in classes:
        attributes = _CLASS_DICT(cls)
        for name in sorted(attributes):
            found = attributes[name]
            if (
                type(found) is GetSetDescriptorType
                and found.__objclass__ is cls
                and name not in ("__dict__", "__weakref__")
            ):
                values.append(found.__get__(value, cls))
    return values


def _instance_dict(value):
    """A value's instance ``__dict__``, read through the ``__dict__``
    descriptor of the first class in its MRO that defines a ``__dict__``,
    when that is the class's own (a getset or member descriptor named
    ``__dict__`` whose ``__objclass__`` is that class), not through a
    ``__getattribute__`` of the value's own: ``_EMPTY`` when it has none,
    ``_UNREADABLE`` when it has one its class hides (a ``__dict__``
    property, or another descriptor stored as ``__dict__``)."""
    cls = type(value)
    for base in _CLASS_MRO(cls):
        found = _CLASS_DICT(base).get("__dict__")
        if found is not None:
            if (
                type(found) in _STATE_DESCRIPTORS
                and found.__name__ == "__dict__"
                and found.__objclass__ is base
            ):
                return found.__get__(value, cls)
            break
    return _UNREADABLE if _DICT_OFFSET(cls) else _EMPTY


def _slot_values(value, skipped=_HELD_MEMBERS) -> list:
    """A value's slot values: those of the member descriptors each class
    in its MRO defines for itself (``__objclass__``), found in the class's
    own attributes, by name, an unset slot as ``_EMPTY``; a class of
    `skipped` (`_HELD_MEMBERS`, or those of it the caller compares
    otherwise) is skipped. ``[_UNREADABLE]`` when a class hides one: a
    member descriptor stored under another name than its own, or a
    ``__slots__`` that is not a ``str``, or a tuple, list, dict, set or
    frozenset of ``str``, or does not name exactly the class's member
    descriptors (one deleted, or ``__slots__`` reassigned). A slot whose
    descriptor is deleted and whose name is also dropped from a reassigned
    ``__slots__`` is not found here; `_hides_state` finds its place in the
    layout."""
    values = []
    for cls in _CLASS_MRO(type(value)):
        if cls in skipped:
            continue
        attributes = _CLASS_DICT(cls)
        members = {
            name: found
            for name, found in attributes.items()
            if type(found) is MemberDescriptorType and found.__objclass__ is cls
        }
        if any(name != found.__name__ for name, found in members.items()):
            return [_UNREADABLE]
        if "__slots__" in attributes and _declared_slots(
            cls, attributes["__slots__"]
        ) != set(members):
            return [_UNREADABLE]
        for name in sorted(members):
            try:
                values.append(members[name].__get__(value, cls))
            except AttributeError:  # a slot never set
                values.append(_EMPTY)
    return values


def _declared_slots(cls, slots) -> set | None:
    """The member names a class's ``__slots__`` declares (private ones
    mangled), else ``None`` when it is not a ``str``, or a tuple, list,
    dict, set or frozenset of ``str``."""
    if issubclass(type(slots), str):
        slots = (slots,)
    elif type(slots) not in (tuple, list, dict, set, frozenset):
        return None
    owner = _CLASS_NAME(cls).lstrip("_")
    names = set()
    for name in slots:
        if not issubclass(type(name), str):
            return None
        if name in ("__dict__", "__weakref__"):
            continue
        if name.startswith("__") and not name.endswith("__") and owner:
            name = f"_{owner}{name}"  # a private slot's mangled name
        names.add(name)
    return names


def _field(value, name):
    """A dataclass field's value, read past a ``__getattribute__`` of the
    value's own (``object.__getattribute__``: a data descriptor storing
    the field elsewhere still answers), ``_EMPTY`` when it is not set."""
    try:
        return object.__getattribute__(value, name)
    except AttributeError:
        return _EMPTY


def _same_factory(old, new) -> bool:
    """Whether two ``defaultdict`` factories are one: as hooks are
    (`_same_hook_code`: by name, closure, defaults and code), or two
    ``functools.partial`` objects of one type by their functions so and
    their arguments, keywords (`_partial_parts`) and attributes
    (`_same_value`)."""
    if old is new:
        return True
    if issubclass(type(old), functools.partial) or issubclass(
        type(new), functools.partial
    ):
        if type(old) is not type(new):
            return False
        (old_func, *old_arguments), (new_func, *new_arguments) = (
            _partial_parts(old),
            _partial_parts(new),
        )
        return (
            _same_factory(old_func, new_func)
            and _same_value(old_arguments, new_arguments)
            and _same_state(old, new)
        )
    return _same_hook_code(old, new)


def _partial_parts(value) -> tuple:
    """A ``functools.partial``'s function, arguments and keywords, read
    through the ``partial`` type (not through properties a subclass of it
    defines)."""
    return (
        functools.partial.func.__get__(value),
        functools.partial.args.__get__(value),
        functools.partial.keywords.__get__(value),
    )


def _equal(old, new) -> bool:
    """``old == new`` by the values' own ``__eq__``, an exception from it
    (an exotic ``__eq__``, a field never set) meaning not equal."""
    try:
        return bool(old == new)
    except Exception:
        return False


def _same_items(old, new) -> bool:
    return len(old) == len(new) and all(
        _same_value(x, y) for x, y in zip(old, new, strict=True)
    )


def _partnered(values, others) -> bool:
    """Whether each of `values` has a type-strict partner among `others`
    (found by hash and ``==``)."""
    partners = {other: other for other in others}
    return all(_same_value(value, partners.get(value, _EMPTY)) for value in values)


def _same_entries(old, new) -> bool:
    """Whether two dicts' ``(key, value)`` entries are the same: as many,
    each key of either with a type-strict partner in the other, holding
    the same value."""
    old_keys, new_keys = [key for key, _ in old], [key for key, _ in new]
    new_values = dict(new)
    return (
        len(old) == len(new)
        and _partnered(old_keys, new_keys)
        and _partnered(new_keys, old_keys)
        and all(_same_value(value, new_values[key]) for key, value in old)
    )


def _same_hook_values(old, new) -> bool:
    """Whether two hooks are one by name and by the values they close over
    and default to, compared type-strictly (`_same_value`: ``1`` is not
    ``True``); a URLconf imported again builds new, equal closures.

    A bound method (one with a ``__self__``, which proxies its function's
    name, code and closure) is one hook with another only when both are
    bound to the same object (``is``, else the same type-strictly) and
    their functions (``__func__``) are one: ``Guard("admin").check`` is not
    ``Guard("anyone").check``. A built-in method without ``__func__`` is
    compared with ``==``. A raw ``staticmethod`` or ``classmethod``
    descriptor is compared by its function (``__func__``), of the same
    descriptor type.

    Known limits: a closure over a mutable object is accepted while the
    objects are equal, and may diverge afterwards (they are compared once,
    at registration); a hook closing over a closure built afresh (a nested
    hook) compares unequal to the one a URLconf imported again builds, as
    functions compare by identity, so a registration compared with it is
    refused, or logged, as a different hook."""
    if old is new:
        return True
    try:
        old_self = getattr(old, "__self__", _EMPTY)
        new_self = getattr(new, "__self__", _EMPTY)
        if old_self is not _EMPTY or new_self is not _EMPTY:
            if old_self is _EMPTY or new_self is _EMPTY:
                return False
            if not _same_value(old_self, new_self):
                return False
            old_func = getattr(old, "__func__", None)
            new_func = getattr(new, "__func__", None)
            if old_func is None or new_func is None:
                return bool(old == new)
            return _same_hook_values(old_func, new_func)
        old_func = getattr(old, "__func__", None)
        new_func = getattr(new, "__func__", None)
        if old_func is not None or new_func is not None:
            # A raw staticmethod or classmethod descriptor proxies its
            # function's name but not its closure or defaults: compare the
            # function's.
            if type(old) is not type(new) or old_func is None or new_func is None:
                return False
            return _same_hook_values(old_func, new_func)
        return (
            getattr(old, "__module__", None) == getattr(new, "__module__", None)
            and getattr(old, "__qualname__", None) == getattr(new, "__qualname__", None)
            and getattr(old, "__qualname__", None) is not None
            and _same_value(_cells(old), _cells(new))
            and _same_value(
                getattr(old, "__defaults__", None), getattr(new, "__defaults__", None)
            )
            and _same_value(
                getattr(old, "__kwdefaults__", None),
                getattr(new, "__kwdefaults__", None),
            )
        )
    except Exception:  # an exotic __eq__: not the same
        return False


def _same_hooks(old: TypeOptions, new: TypeOptions, *, same) -> bool:
    """Whether two sets of hooks are the same: their hook callables by
    `same` (`_same_hook_code`, `_same_hook_values` or `_identical`, none of
    which raises an ``Exception``), their other options
    (``content_filter``, ``methods``, ``ui_authorization``) by ``==``
    (`_equal`: an ``Exception`` from the comparison, as from a
    ``content_filter`` that is no bool, means not the same). It raises no
    ``Exception`` (a ``KeyboardInterrupt`` or ``SystemExit`` from an
    ``__eq__`` still propagates)."""

    def pairs(a, b):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))

    def optional(a, b):
        return a is b if a is None or b is None else same(a, b)

    return (
        pairs(old.checks, new.checks)
        and pairs(old.object_checks, new.object_checks)
        and _equal(old.content_filter, new.content_filter)
        and all(
            optional(getattr(old, name), getattr(new, name))
            for name in ("compute", *WRITE_HOOKS, *READ_HOOKS)
        )
        and _equal(old.methods, new.methods)
        and _equal(old.ui_authorization, new.ui_authorization)
    )


def _identical(x, y) -> bool:
    return x is y


def _same_hook_code(old, new) -> bool:
    """Whether two hooks are one by name, by the values they close over and
    default to (a bound method's by its object too), and by their code
    (`_same_hook_values`, and equal code objects): a URLconf imported again
    builds new, equal closures, while two functions of one name (two
    lambdas) are not one hook. Code is compared only for a plain function
    (`_hook_function`: a ``types.FunctionType``, itself or wrapped in a
    bound method, ``staticmethod`` or ``classmethod``); any other hook (a
    callable object, whatever ``__code__`` it answers, a
    ``functools.partial``, a built-in) is one only with itself. It raises
    no ``Exception``: one raised while comparing means not the same."""
    if old is new:
        return True
    if not _same_hook_values(old, new):
        return False
    try:
        old_function, new_function = _hook_function(old), _hook_function(new)
        return (
            old_function is not None
            and new_function is not None
            and old_function.__code__ == new_function.__code__
        )
    except Exception:  # an exotic hook: not the same
        return False


def _hook_function(hook):
    """The plain function a hook is (``types.FunctionType``), or wraps as a
    bound method, ``staticmethod`` or ``classmethod`` (read through that
    type's ``__func__``), else ``None``."""
    if type(hook) in (MethodType, staticmethod, classmethod):
        hook = type(hook).__func__.__get__(hook)
    return hook if type(hook) is FunctionType else None


def _stored(options: TypeOptions) -> bool:
    """Whether `options` are a stored type's (no ``compute``)."""
    return options.compute is None


def register_type_options(
    type_iri: str, options: TypeOptions, *, slug: str, label: str | None = None
) -> None:
    """Record `options` as the hooks of the type `type_iri`, registered as
    `slug`. The same slug registering again **replaces** them (a URLconf
    imported again): never merged, and a WARNING names the type unless every
    hook is the same by name and by the values it closes over or defaults to.
    A different slug registering an IRI already registered must carry the very
    same hooks (the same objects; `ImproperlyConfigured` naming both slugs
    otherwise): its options would replace the other slug's, and a dropped
    hook only ever allows more. A slug that registers under another IRI
    releases its old one.

    With a `label` (an API version's label), they are that version's
    (`type_options`, `slug_for`), recorded apart from the unversioned ones,
    which they never touch: each version serves an IRI under one slug of its
    own, with hooks of its own (a computed type's ``compute``). Registering
    again within the version replaces its options and its slug for the IRI,
    with the same hooks only (`_same_hook_code`, as below;
    ``ImproperlyConfigured`` otherwise, and nothing recorded: a label's
    declaration is fixed for the process, and every URLconf routing the
    version reads its hooks); a slug that registers under another IRI
    releases its old one in that version.

    A stored type (options without ``compute``) registered both unversioned
    and by a version, in either order, must have the same hooks in both
    (`_same_hook_code`: the same by name, by the values they close over and
    default to, and by their code; ``ImproperlyConfigured`` naming both
    otherwise, and nothing recorded): a write through one would skip the
    other's checks, as through two slugs above. The rest of a stored type's
    spec, and its hooks between versions, are compared by
    ``scrud_django.registration.TypeSpec.register`` (one representation per
    stored type in the process) before it records them here. A computed
    type is each version's own.

    A `label` no API version could have is a ``ValueError``
    (`scrud_django.core.versions.check_version_label`), nothing recorded."""
    check_version_label(label, what=f"register_type_options({type_iri!r})")
    if label is not None:
        _register_versioned(type_iri, options, slug=slug, label=label)
        return
    with _OPTIONS_LOCK:
        if _stored(options):
            for (other, iri), versioned in list(_VERSIONED_OPTIONS.items()):
                if (
                    iri == type_iri
                    and _stored(versioned)
                    and not _same_hooks(versioned, options, same=_same_hook_code)
                ):
                    raise ImproperlyConfigured(
                        f"The slug {slug!r} registers the stored type "
                        f"{type_iri!r} with other hooks than the API version "
                        f"{other!r} (slug "
                        f"{_VERSIONED_IRI_SLUGS.get((other, iri))!r}): a "
                        "write through one would skip the other's checks. "
                        "Register the same hooks wherever the type is "
                        "served (a hook bound to an object, the same object "
                        "or one equal to it, by an __eq__ of its own), or "
                        "give each representation its own type IRI."
                    )
        previous = _OPTIONS.get(type_iri)
        others = _IRI_SLUGS.get(type_iri, set()) - {slug}
        if previous is not None:
            if others and not _same_hooks(previous, options, same=_identical):
                raise ImproperlyConfigured(
                    f"The slugs {sorted(others)} and {slug!r} both register "
                    f"the type {type_iri!r} with different hooks: register "
                    "the same hooks, or give each its own type IRI."
                )
            if not others and not _same_hooks(
                previous, options, same=_same_hook_values
            ):
                logger.warning(
                    "The hooks of the type %s (slug %r) replace different "
                    "ones registered before for it.",
                    type_iri,
                    slug,
                )
        old_iri = _SLUG_IRIS.get(slug)
        if old_iri is not None and old_iri != type_iri:
            slugs = _IRI_SLUGS.get(old_iri, set())
            slugs.discard(slug)
            if not slugs:
                _IRI_SLUGS.pop(old_iri, None)
                _OPTIONS.pop(old_iri, None)
        _OPTIONS[type_iri] = options
        _SLUG_IRIS[slug] = type_iri
        _IRI_SLUGS.setdefault(type_iri, set()).add(slug)


def _register_versioned(type_iri, options, *, slug, label) -> None:
    key = (label, type_iri)
    with _OPTIONS_LOCK:
        unversioned = _OPTIONS.get(type_iri)
        if (
            unversioned is not None
            and _stored(options)
            and _stored(unversioned)
            and not _same_hooks(unversioned, options, same=_same_hook_code)
        ):
            raise ImproperlyConfigured(
                f"The API version {label!r} registers the stored type "
                f"{type_iri!r} (slug {slug!r}) with other hooks than its "
                f"unversioned registration (slugs "
                f"{sorted(_IRI_SLUGS.get(type_iri, ()))}): a write through "
                "the version would skip the unversioned registration's "
                "checks. Register the same hooks wherever the type is "
                "served (a hook bound to an object, the same object or one "
                "equal to it, by an __eq__ of its own), or give the "
                "version's representation its own type IRI."
            )
        previous = _VERSIONED_OPTIONS.get(key)
        if previous is not None and not _same_hooks(
            previous, options, same=_same_hook_code
        ):
            raise ImproperlyConfigured(
                f"The API version {label!r} registers the type {type_iri!r} "
                f"(slug {slug!r}) again with other hooks than it registered "
                "before: every route of the version serving the type, "
                "whichever URLconf built it, would answer with them. A "
                "label's declaration is fixed for the process: register the "
                "same hooks (a hook bound to an object, the same object or "
                "one equal to it, by an __eq__ of its own), or give the "
                "other declaration a label of its own."
            )
        old_slug = _VERSIONED_IRI_SLUGS.get(key)
        if old_slug is not None and old_slug != slug:
            _VERSIONED_SLUG_IRIS.pop((label, old_slug), None)
        old_iri = _VERSIONED_SLUG_IRIS.get((label, slug))
        if old_iri is not None and old_iri != type_iri:
            _VERSIONED_IRI_SLUGS.pop((label, old_iri), None)
            _VERSIONED_OPTIONS.pop((label, old_iri), None)
        _VERSIONED_OPTIONS[key] = options
        _VERSIONED_SLUG_IRIS[(label, slug)] = type_iri
        _VERSIONED_IRI_SLUGS[key] = slug


class _Serving:
    """The type of `SERVING`."""

    def __repr__(self):
        return "SERVING"


#: The default `label` of the lookups below: the version serving the work
#: in hand (`scrud_django.core.versions.serving_label`), ``None`` outside
#: any.
SERVING = _Serving()


def _label(label) -> str | None:
    return serving_label() if label is SERVING else label


def _built_in_slug(type_iri: str) -> str | None:
    """The slug of the built-in type `type_iri` (an unversioned
    registration with no hooks, served by every API), ``None`` for any
    other."""
    # Imported here: registration imports this module.
    from scrud_django.registration import built_in_slug

    return built_in_slug(type_iri)


def type_options(type_iri: str, *, label=SERVING) -> TypeOptions:
    """The options registered for the type `type_iri` in the version `label`
    (by default the serving one, `SERVING`).

    In a version: that version's when it registered the type, else the
    unversioned ones; never another version's (a computed type it removed
    is not computed as an earlier version computed it). A built-in type
    registered by neither has none (`TypeOptions()`); any other is a
    ``LookupError``, never answered with no hooks: the version's routing
    finds no type it does not serve (a 404 first), so only a state that
    cannot arise reaches it.

    Outside any version (``None``): the unversioned ones; else, for a
    stored type only registered by versions, the first version's (a stored
    type's hooks are the same in every version, ``scrud_django.E016``, and
    wherever it is served, `register_type_options`); else `TypeOptions()`.
    A computed type's are never read outside the versions computing it."""
    label = _label(label)
    if label is not None:
        found = _VERSIONED_OPTIONS.get((label, type_iri))
        if found is None:
            found = _OPTIONS.get(type_iri)
        if found is not None:
            return found
        if _built_in_slug(type_iri) is not None:
            return TypeOptions()
        family = _code_family_for(type_iri) or _stored_family_for(type_iri)
        if family is not None:
            return family.options
        raise LookupError(
            f"The API version {label!r} has no registration of the type "
            f"{type_iri!r}, nor has any unversioned API: it has no hooks to "
            "answer with."
        )
    found = _OPTIONS.get(type_iri)
    if found is not None:
        return found
    for (_, iri), options in list(_VERSIONED_OPTIONS.items()):
        if iri == type_iri and _stored(options):
            return options
    # Only code families carry options (a stored one supplies versions): no
    # database is read for a type in no registry.
    family = _code_family_for(type_iri)
    return TypeOptions() if family is None else family.options


def _code_family_for(type_iri: str):
    """The code family `type_iri` falls under, for a type in no registry.
    Imported here: families import this module."""
    from scrud_django.core.families import code_family_for

    return code_family_for(type_iri)


def _stored_family_for(type_iri: str):
    """The family (stored or code) `type_iri` falls under, ``None`` when
    there is none or the database cannot answer."""
    from scrud_django.core.families import database_guarded, family_for

    return database_guarded(family_for, None, type_iri)


def unversioned_type_iri(slug: str, label: str | None) -> str | None:
    """The IRI of the type an unversioned registration serves under `slug`,
    as the API version `label` reads it (``None``: outside any version):
    ``None`` when no unversioned registration names the slug, or when
    `label` serves that type under another slug (the slug is not the
    version's then). A version's own registration of `slug`
    (`versioned_type_iri`) is read before it."""
    type_iri = _SLUG_IRIS.get(slug)
    if type_iri is None or label is None:
        return type_iri
    own = _VERSIONED_IRI_SLUGS.get((label, type_iri))
    return type_iri if own is None or own == slug else None


def type_options_for_slug(slug: str, *, label=SERVING) -> TypeOptions:
    """The options of the type registered under `slug` in `label` (by
    default the serving one): that version's type of the slug when it
    registered one; else the unversioned slug's (unless the version serves
    that type under another slug, `unversioned_type_iri`); never another
    version's, which may have registered another type under the slug.
    Outside any version, the unversioned slug's alone. Else the options of
    the code family of a type a family serves under `slug` there, read
    only when an API serving `label` mounts a family router
    (`core.urls.mounts_family_router`, by `label` alone). `TypeOptions()`
    when none is found."""
    label = _label(label)
    if label is not None:
        type_iri = _VERSIONED_SLUG_IRIS.get((label, slug))
        if type_iri is not None:
            return _VERSIONED_OPTIONS.get((label, type_iri), TypeOptions())
    type_iri = unversioned_type_iri(slug, label)
    if type_iri is not None:
        return _OPTIONS.get(type_iri, TypeOptions())
    from scrud_django.core.families import (
        code_family_for,
        database_guarded,
        served_family_type,
    )
    from scrud_django.core.urls import mounts_family_router

    if not mounts_family_router(label=label):
        return TypeOptions()
    row = database_guarded(served_family_type, None, slug, label=label)
    family = None if row is None else code_family_for(row.type_uri)
    return TypeOptions() if family is None else family.options


def versioned_type_iri(slug: str, label: str | None) -> str | None:
    """The IRI of the type the API version `label` registered under `slug`;
    ``None`` when it registered none, or for no version (``None``)."""
    if label is None:
        return None
    return _VERSIONED_SLUG_IRIS.get((label, slug))


def _versioned_slug(type_iri: str, label: str | None) -> str | None:
    """The slug the version `label` serves the type `type_iri` under, if it
    registered it."""
    if label is None:
        return None
    return _VERSIONED_IRI_SLUGS.get((label, type_iri))


def slug_for(type_iri: str, *, label=SERVING, families: bool = True) -> str:
    """The slug of the type `type_iri` in `label` (by default the serving
    one): that version's when it registered the type; else its unversioned
    slug (of several, the first in sorted order that the version does not
    register another type under); never another version's; else, with
    `families`, the slug of a stored type a family serves there
    (`_family_slug`, which reads the database). Outside any version, its
    unversioned slug alone. ``LookupError`` when none is found."""
    label = _label(label)
    slug = _versioned_slug(type_iri, label)
    if slug is not None:
        return slug
    for slug in sorted(_IRI_SLUGS.get(type_iri, ())):
        if label is None or _VERSIONED_SLUG_IRIS.get((label, slug)) is None:
            return slug
    slug = _family_slug(type_iri, label) if families else None
    if slug is not None:
        return slug
    where = (
        "outside any API version" if label is None else f"in the API version {label!r}"
    )
    raise LookupError(f"The type {type_iri!r} is registered under no slug {where}.")


def _family_slug(type_iri: str, label: str | None) -> str | None:
    """The slug of the stored type `type_iri` when a family the version
    `label` is served serves it (`core.families.served_family_type`), else
    ``None``: with no database read when no API serving `label` mounts a
    family router (`core.urls.mounts_family_router`, by `label` alone: two
    unversioned APIs are not told apart)."""
    from scrud_django.core.families import database_guarded, served_family_type
    from scrud_django.core.urls import mounts_family_router
    from scrud_django.models import ResourceType
    from scrud_django.registration import latest_revision_first, type_db

    if not mounts_family_router(label=label):
        return None

    def find():
        row = latest_revision_first(
            ResourceType.objects.using(type_db()).filter(type_uri=type_iri)
        ).first()
        if row is None:
            return None
        served = served_family_type(row.slug, label=label)
        if served is not None and served.type_uri == type_iri:
            return row.slug
        return None

    return database_guarded(find, None)


def route_name(
    resource_type, kind: str, *, label=SERVING, families: bool = True
) -> str:
    """The name of `resource_type`'s API route of `kind` (``"list"`` or
    ``"detail"``; ``ValueError`` for another) in `label` (by default the
    serving one): ``<slug>-<kind>``, with the slug the type is served under
    there (`served_slug`, which raises ``LookupError`` for a type the
    version does not serve; without `families`, for one only a family
    serves there, whose routes are the family router's)."""
    if kind not in ROUTE_KINDS:
        raise ValueError(f"route_name: the kind {kind!r} is not one of {ROUTE_KINDS}.")
    return f"{served_slug(resource_type, label=label, families=families)}-{kind}"


def served_slug(resource_type, *, label=SERVING, families: bool = True) -> str:
    """The slug `resource_type` is served under in `label` (by default the
    serving one). In a version: its `slug_for` (the version's slug, else an
    unversioned one, else, with `families`, a family's), or a built-in
    type's own slug; ``LookupError`` when the version serves the type under
    none (the row's slug, the first registration's, may be another
    version's, or another type's in this one). Outside any version, the
    row's own (``resource_type.slug``, as before versions: nothing but the
    slug is read of it)."""
    label = _label(label)
    if label is None:
        return resource_type.slug
    try:
        return slug_for(resource_type.type_uri, label=label, families=families)
    except LookupError:
        if _built_in_slug(resource_type.type_uri) is not None:
            return resource_type.slug
        raise


def _forget_version(label: str) -> None:
    """Forget every registration of the API version `label` (its options
    and slugs), when ``scrud_django.ninja.api._forget_version`` resets it
    (a test's reset, or the label's first build failing). A version built
    again keeps them, as its declaration is fixed for the process."""
    with _OPTIONS_LOCK:
        for registry in (
            _VERSIONED_OPTIONS,
            _VERSIONED_IRI_SLUGS,
            _VERSIONED_SLUG_IRIS,
        ):
            for key in [key for key in registry if key[0] == label]:
                del registry[key]


# The attribute of a route's view that `mark_route` sets.
ROUTE_AUTHORIZATION_ATTR = "scrud_route_authorization"

# What `route_authorization` says of a view no trusted builder marked.
UNRECORDED_ROUTE = (
    "its API routes were not built by registration (resource_type_urls, "
    "computed_urls) or by scrud's ninja api(), so nothing tells what "
    "authorizes them"
)


@dataclass(frozen=True)
class RouteAuthorization:
    """What the builder of a route's `view` recorded of it: `drf_only`, what
    of it authorizes beyond the core's checks (``None``: nothing; the view's
    authorization is the core's)."""

    view: Any = field(repr=False, compare=False)
    drf_only: str | None = None
    slug: str | None = None


def mark_route(view, drf_only: str | None = None, slug: str | None = None):
    """Mark `view`, a route's view a trusted builder built (DRF's
    ``registration.resource_type_urls`` and ``computed_urls``, the ninja
    ``api()``), with what of it authorizes beyond the core's checks
    (`drf_only`, a description naming it; ``None`` for nothing), and return
    it. The mark names `view` itself: a view wrapping it (whose
    ``functools.wraps`` copies the mark) is not marked, as it may authorize
    on its own. `slug` is the type the route was built for (``None``: not
    recorded)."""
    setattr(view, ROUTE_AUTHORIZATION_ATTR, RouteAuthorization(view, drf_only, slug))
    return view


def route_slug(view) -> str | None:
    """The slug of the type `view` was marked as built for (`mark_route`), or
    ``None`` for a view unmarked or marked without one."""
    mark = getattr(view, ROUTE_AUTHORIZATION_ATTR, None)
    if not isinstance(mark, RouteAuthorization) or mark.view is not view:
        return None
    return mark.slug


def route_authorization(view) -> str | None:
    """What of `view`, a type's API route's view, authorizes beyond the
    core's checks, as its builder marked it (`mark_route`): ``None`` for
    nothing; `UNRECORDED_ROUTE` for a view no trusted builder marked (a view
    routed by hand, or one wrapping a marked view), which fails closed."""
    mark = getattr(view, ROUTE_AUTHORIZATION_ATTR, None)
    if not isinstance(mark, RouteAuthorization) or mark.view is not view:
        return UNRECORDED_ROUTE
    return mark.drf_only


def drf_only_authorization(slug: str, view) -> str | None:
    """What of `view`, the view the API route of the type `slug` resolves to
    in the URLconf serving the request, authorizes beyond the core's checks
    (`route_authorization`), which a front end reading through the core
    alone cannot ask, so must refuse the type; ``None`` when nothing does,
    or when the type declares that the core's checks are complete for it:
    its options (`type_options_for_slug`) hold both ``checks`` and
    ``object_checks`` (its rules, declared to the core), or
    ``ui_authorization="core"``. The hooks are loaded first
    (`ensure_hooks_loaded`)."""
    authorization = route_authorization(view)
    if authorization is None:
        return None
    ensure_hooks_loaded()
    options = type_options_for_slug(slug)
    if options.ui_authorization == CORE_AUTHORIZATION or (
        options.checks and options.object_checks
    ):
        return None
    return authorization


def note_type_slug(slug: str | None) -> None:
    """Note that a type was registered as `slug` in this process
    (`type_slugs`); ``None`` or ``""`` notes nothing."""
    if slug:
        with _OPTIONS_LOCK:
            _TYPE_SLUGS.add(slug)


def type_slugs() -> list[str]:
    """The slugs of the types registered in this process, sorted: noted
    (`note_type_slug`, by every ``ResourceTypeRegistration``) or registered
    with options (`register_type_options`)."""
    with _OPTIONS_LOCK:
        return sorted(_TYPE_SLUGS | set(_SLUG_IRIS))


def hooks_loaded() -> bool:
    """Whether any type's options have been registered in this process
    (unversioned, or by an API version)."""
    return bool(_SLUG_IRIS) or bool(_VERSIONED_SLUG_IRIS)


def ensure_hooks_loaded() -> None:
    """Import ``settings.ROOT_URLCONF`` once per process, so that a process
    that never served a request (a worker, a shell) has the hooks its
    URLconf registers; with no ROOT_URLCONF set there is nothing to import.
    A second thread waits until the first has finished; a call from the
    importing thread (the URLconf's own import may ask for requirements)
    returns at once; a failed import raises and is tried again by the next
    call."""
    global _loaded, _loading_thread
    if _loaded or _loading_thread == threading.get_ident():
        return
    with _LOAD_LOCK:
        if _loaded:
            return
        _loading_thread = threading.get_ident()
        try:
            urlconf = getattr(settings, "ROOT_URLCONF", None)
            if urlconf:
                importlib.import_module(urlconf)
            _loaded = True
        finally:
            _loading_thread = None


def has_hooks(options: TypeOptions) -> bool:
    """Whether `options` hold an authorization hook (``checks`` or
    ``object_checks``): the write and read hooks and ``methods`` are
    none."""
    return bool(options.checks or options.object_checks)


@register_stored_contexts_leaf
class HookLeaf(Leaf):
    """The `Leaf` of a type's ``checks`` and ``object_checks`` (`options`),
    each called with `resource_type`:

    - ``has_permission``: a POST, PUT or PATCH (`BODY_METHODS`; not
      scrudful's body-less copy of an OPTIONS, ``access.checks_allow``)
      whose body is a JSON object must be allowed by every check in each
      context it writes (`rbac_contexts_of`); any other request is (a body
      that is no object is left to the body's validation, as for a type
      without hooks);
    - ``has_object_permission``: every object check and, for a request
      whose method is not a safe one (`SAFE_METHODS`: a PUT, PATCH or
      DELETE, or any method it cannot tell), every check in **each** context
      the object is stored in (``contexts_for``), so that a write refused
      in a context can neither delete a resource stored there nor move it
      out (a refused write of a readable resource stays a 403: the
      readability check asks a GET); a GET, HEAD or OPTIONS asks the object
      checks alone;
    - ``has_context_permission``: every check.

    A hook is given a mapping (a resource's content, a body) as it is, and
    a `Resource` (scrudful's OPTIONS checks) as its content; any other
    object is a ``TypeError``. A hook allows by returning ``True``: any
    other return (``None``, ``"no"``, ``1``) refuses.

    ``checks`` govern writes (the request check, the object check of a PUT,
    PATCH or DELETE in each stored context, the post-save check, which
    asks ``has_context_permission`` in each context of the saved resource
    whatever ``overrides_object_checks`` says, and a workflow transition's
    ``narrow``); ``object_checks`` govern reads and objects: only they
    make a list check its objects one by one (``overrides_object_checks``).

    It grants nothing, so no grants are asked for it, and none beside it
    (the core knows it by its class, `scrud_django.core.requirements.is_hook`):
    the requirement it is in holds the grants (`GrantsLeaf`, or a DRF view's
    own permissions).
    It reads a resource's contexts from its content (`resource_contexts`),
    and names `type_iri` (by default the type's ``type_uri``)."""

    reads_each_context = True

    def __init__(self, resource_type, options: TypeOptions, *, type_iri=None):
        self.resource_type = resource_type
        self.options = options
        self.type_iri = resource_type.type_uri if type_iri is None else type_iri

    def __repr__(self):
        return f"HookLeaf({self.type_iri!r})"

    @property
    def overrides_object_checks(self):
        return bool(self.options.object_checks)

    @property
    def narrow(self):
        """Each check as a workflow ``narrow`` callable, ``(request, body,
        context) -> bool``."""

        def narrowing(check):
            def narrow(request, body, context):
                return check(request, self.resource_type, body, context) is True

            return narrow

        return tuple(narrowing(check) for check in self.options.checks)

    def contexts_for(self, obj):
        return resource_contexts(obj)

    def has_permission(self, request, body):
        if request.method not in BODY_METHODS or access.checks_allow(request):
            return True
        content = access.contexts_body(body)
        if not isinstance(content, Mapping):
            return True
        # A body naming no context (``rbac_context: []``) is written in the
        # default one, as scoped-rbac authorizes it; never in none.
        contexts = rbac_contexts_of(content) or [DEFAULT_CONTEXT]
        return all(
            self.has_context_permission(request, content, context)
            for context in contexts
        )

    def has_object_permission(self, request, obj):
        obj = _as_content(obj)
        if not all(
            check(request, self.resource_type, obj) is True
            for check in self.options.object_checks
        ):
            return False
        if getattr(request, "method", None) in SAFE_METHODS:
            return True
        # A write (PUT, PATCH, DELETE) acts in the contexts the resource is
        # stored in: every check must allow it in each of them (all, where
        # an IsAuthorized's has_object_permission takes any: a refused
        # context refuses the write whatever the resource's other ones).
        return all(
            self.has_context_permission(request, obj, context)
            for context in self.contexts_for(obj)
        )

    def has_context_permission(self, request, obj, context):
        obj = _as_content(obj)
        return all(
            check(request, self.resource_type, obj, context) is True
            for check in self.options.checks
        )


def _as_content(obj):
    """`obj` as a hook is given it: a mapping (a resource's content, or a
    body) as it is; anything else (the `Resource` scrudful's OPTIONS checks,
    as ``get_object()`` returns it) as its content (`content_of`); any other
    object is a ``TypeError``: its content would read as ``{}``, and its
    contexts as the default one, so the checks would be asked where the
    object is not."""
    if isinstance(obj, Mapping):
        return obj
    if isinstance(obj, Resource):
        return content_of(obj)
    raise TypeError(
        f"A hook is given a mapping or a Resource, not {type(obj).__name__}."
    )


def hook_leaf(resource_type, slug: str, *, type_iri=None) -> HookLeaf | None:
    """The `HookLeaf` of the hooks registered for the type `slug`
    (`type_options_for_slug`), or ``None`` when it has none."""
    return _leaf_of(resource_type, type_options_for_slug(slug), type_iri)


def _leaf_of(resource_type, options, type_iri=None) -> HookLeaf | None:
    if not has_hooks(options):
        return None
    return HookLeaf(resource_type, options, type_iri=type_iri)


def requirement_for(resource_type, slug: str | None = None) -> Requirement:
    """What `resource_type` requires of a request and an object: its grants
    (`GrantsLeaf` on its ``type_uri``) and, when it has hooks (found by its
    ``type_uri``, in the serving version: `type_options`), its `HookLeaf`.
    `slug` defaults to ``resource_type.slug``; a given one that is neither
    it nor the slug the serving version serves the type under (`slug_for`)
    is a mistake (`ImproperlyConfigured`). The hooks are loaded first
    (`ensure_hooks_loaded`)."""
    if (
        slug is not None
        and slug != resource_type.slug
        and slug != _versioned_slug(resource_type.type_uri, serving_label())
    ):
        raise ImproperlyConfigured(
            f"requirement_for was given the slug {slug!r} for the type "
            f"{resource_type.type_uri!r}, whose slug is {resource_type.slug!r}."
        )
    ensure_hooks_loaded()
    entries: list[Leaf] = [GrantsLeaf(resource_type.type_uri)]
    leaf = _leaf_of(resource_type, type_options(resource_type.type_uri))
    if leaf is not None:
        entries.append(leaf)
    return Requirement.of(entries, caller="requirement_for")
