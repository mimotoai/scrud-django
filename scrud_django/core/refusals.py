"""A refusal's ``reasons`` (scoped-rbac 0.13): the messages of the
requester's conditions that refused it (spec
``2026-12-06-requester-grant-conditions-design``, §4, "Messages on
refusal").

scoped-rbac's checks give them deferred (a function, called when they are
first read): they evaluate the conditions again, which read the
operation's facts (`scrud_django.core.facts`), the transition the workflow
check asks and the operators' state, as the check that refused read them.
Read outside the block that check ran in (its error answer is built after
it), they would read other facts: null ones, for a write whose checks are
over. So they are read, and kept, before that block ends (`resolve`), by
each block of the facts' marks (`scrud_django.core.facts`) a refusal
leaves, and where a check answering a ``bool`` is turned into a refusal
(`scrud_django.core.resources.check_request`, ``check_object``,
`scrud_django.core.writes.check_post_save`)."""

import logging
from contextlib import contextmanager

from django.core.exceptions import PermissionDenied
from scoped_rbac import access

logger = logging.getLogger(__name__)

#: The statuses of a refusal, which may carry reasons.
REFUSAL_STATUSES = frozenset({401, 403})


def is_refusal(exc) -> bool:
    """Whether `exc` is answered as a refusal, a 401 or 403: scoped-rbac's
    ``AccessDenied``, Django's ``PermissionDenied``, or an error of one of
    those statuses (DRF's ``PermissionDenied``, ``NotAuthenticated``)."""
    return isinstance(exc, access.AccessDenied | PermissionDenied) or (
        getattr(exc, "status_code", None) in REFUSAL_STATUSES
    )


def reasons_of(exc, request=None) -> tuple[str, ...]:
    """The reasons of the refusal `exc`: its own ``reasons`` whenever it has
    the attribute, even empty (scoped-rbac's ``AccessError``, a DRF error
    ``drf_error`` gave them to); else those a check recorded on `request`
    (``access.recorded_reasons``), as scoped-rbac's
    ``rest._refusal_reasons`` reads them (ledger ruling R4). Deferred ones
    are computed now, and kept."""
    if hasattr(exc, "reasons"):
        return tuple(exc.reasons or ())
    if request is None:
        return ()
    return access.recorded_reasons(request)


def resolve(exc, request) -> None:
    """Read the reasons of `exc`, when it is a refusal (`is_refusal`), now,
    in the block it leaves: they are computed as the check that refused
    read the facts, and kept for its answer. A failure to compute them is
    logged and leaves them deferred: the refusal is answered as before
    (its answer reads them, or fails, as it would have)."""
    if request is None or not is_refusal(exc):
        return
    try:
        reasons_of(exc, request)
    except Exception:
        logger.warning("The reasons of a refusal could not be read", exc_info=True)


def without_reasons(exc: access.AccessDenied) -> access.AccessDenied:
    """A refusal like `exc` (its class, hence its code, and its message)
    without its ``reasons``, for a requester who may not be told them;
    ``access.AccessDenied`` of its message when its class takes no message
    alone (or gives reasons of its own)."""
    try:
        bare = type(exc)(exc.message)
    except TypeError:
        return access.AccessDenied(exc.message)
    return access.AccessDenied(exc.message) if bare.reasons else bare


#: The record of reasons as scoped-rbac holds it (deferred ones not yet
#: computed). scoped-rbac 0.13 has no public reader of it: its private
#: ``_recorded`` is used, and, should it go, the public ``recorded_reasons``
#: (which computes deferred reasons when read, in the block reading them).
#: Pinned by ``tests/test_upstream_drift.py``; follow-up
#: ``refusal-record-accessor``.
_raw_record = getattr(access, "_recorded", access.recorded_reasons)


@contextmanager
def record_kept(request):
    """A block whose checks' record of reasons (``access.record_reasons``)
    does not outlive it: the record `request` held before is restored when
    it ends, deferred reasons still deferred. For checks that filter rather
    than refuse (a list's, a readability's): a row they leave out leaves no
    reasons for a later refusal to answer with, and the reasons of the
    refusal being answered (on a copy of the request sharing its record,
    DRF's ``clone_request``) are not erased."""
    saved = _raw_record(request)
    try:
        yield
    finally:
        access.record_reasons(request, saved)
