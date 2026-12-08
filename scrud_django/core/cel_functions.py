"""The CEL functions scrud registers with scoped-rbac
(``scoped_rbac.conf.register_cel_function``, in ``ScrudConfig.ready``), so
that plain CEL grant conditions and a ``scrud_workflow`` condition's
``when`` share them (#60, spec ``2026-12-06-requester-grant-conditions-design``,
Part 2 §3).

- ``changed(stored, proposed, keys)``: `changed`.

cel-cpp dispatches a function on the concrete types of its arguments, and a
``dyn`` parameter matches none, so each function is declared with an
overload per shape it takes (`changed_decl`). A call of another shape is an
evaluation error, which leaves the condition undetermined: it does not
allow.
"""

from collections.abc import Mapping, Sequence

from cel_expr_python import cel

_MAP = cel.Type.Map(cel.Type.DYN, cel.Type.DYN)
_LIST = cel.Type.List(cel.Type.DYN)


def _same(a, b) -> bool:
    """Whether the JSON values `a` and `b` are the same: numbers by value
    (``1`` is ``1.0``), but a boolean only as the same boolean (``true`` is
    not ``1``); objects with the same keys, and arrays of the same length,
    holding the same values."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, Mapping) or isinstance(b, Mapping):
        return (
            isinstance(a, Mapping)
            and isinstance(b, Mapping)
            and a.keys() == b.keys()
            and all(_same(a[k], b[k]) for k in a)
        )
    if isinstance(a, list | tuple) or isinstance(b, list | tuple):
        return (
            isinstance(a, list | tuple)
            and isinstance(b, list | tuple)
            and len(a) == len(b)
            and all(_same(x, y) for x, y in zip(a, b, strict=True))
        )
    return a == b


def changed(stored: Mapping | None, proposed: Mapping, keys: Sequence) -> bool:
    """Whether any key in `keys` differs between `stored` and `proposed`
    (the ``stored`` and ``proposed`` facts): a key present on one side only
    counts as changed, one absent from both does not. When `stored` is
    ``None`` (``null``: a create), every key present in `proposed`
    counts. A key that is not a string names no JSON field: ``TypeError``,
    so the CEL call is an error (undetermined), never "not changed"."""
    for key in keys:
        if type(key) is not str:
            raise TypeError(f"changed() keys must be strings, not {key!r}")
    if stored is None:
        return any(key in proposed for key in keys)
    for key in keys:
        if (key in stored) != (key in proposed):
            return True
        if key in stored and not _same(stored[key], proposed[key]):
            return True
    return False


#: `changed`'s declaration: ``(map, map, list)``, and ``(null, map, list)``
#: for a ``null`` ``stored``.
changed_decl = cel.FunctionDecl(
    "changed",
    [
        cel.Overload(
            "scrud_changed_map_map_list",
            cel.Type.BOOL,
            [_MAP, _MAP, _LIST],
            impl=changed,
        ),
        cel.Overload(
            "scrud_changed_null_map_list",
            cel.Type.BOOL,
            [cel.Type.NULL, _MAP, _LIST],
            impl=changed,
        ),
    ],
)
