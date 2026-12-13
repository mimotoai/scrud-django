"""Action kinds (#63): the code that performs one action for one recipient.
`action_kinds()` builds the kinds named by ``SCRUD_OUTBOX["ACTION_KINDS"]``;
`EmailKind` is the first."""

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from django.conf import settings
from django.core.mail import send_mail
from django.template import Context, Engine, Library, TemplateSyntaxError
from django.template.defaulttags import DebugNode
from django.template.loader_tags import ExtendsNode, IncludeNode
from django.utils.module_loading import import_string

from .conf import action_kind_paths


@dataclass(frozen=True)
class Action:
    """One action for one recipient. `resource` is the instance's content as
    the recipient GETs it (its type's ``read_view``, else as stored), and
    `resource` and `trigger` are the recipient's own copies. `run` is the
    `ActionRun` (``None`` in tests)."""

    recipient: Any
    recipient_iri: str
    resource: Mapping
    href: str | None
    type_uri: str
    resource_pk: str
    trigger: Mapping
    config: Mapping
    run: Any = None


class ActionKind(Protocol):
    def validate(self, config) -> list[str]:
        """Reasons `config` is not acceptable (empty when it is)."""

    def deliver(self, action: Action) -> None:
        """Perform `action`; raise when it fails."""


class NoAddress(ValueError):
    """The recipient has nothing to send to; the sender drops the delivery."""


_cache: dict[tuple, dict[str, ActionKind]] = {}


def action_kinds() -> dict[str, ActionKind]:
    """The configured kinds by name, instances cached per configured paths."""
    paths = action_kind_paths()
    key = tuple(sorted(paths.items()))
    if key not in _cache:
        _cache[key] = {name: import_string(path)() for name, path in paths.items()}
    return dict(_cache[key])


def kind_named(name: str) -> ActionKind | None:
    return action_kinds().get(name)


#: The built-in tags and filters whose output grows with an argument, not
#: with the data rendered: ``{% lorem 9999999 w %}``, ``ljust``, ``rjust``,
#: ``center``, ``stringformat`` (``"%9999999s"``) and ``floatformat`` (its
#: decimal places) each render megabytes from a few characters. The email
#: engine is built without them (`_bounded_engine`), so a template naming
#: one is a syntax error, refused when the policy is written, and fails to
#: render if it was stored before.
UNBOUNDED_TAGS = frozenset({"lorem"})
UNBOUNDED_FILTERS = frozenset(
    {"ljust", "rjust", "center", "stringformat", "floatformat"}
)


def _refused_tag(name):
    def compile_refused(parser, token):
        raise TemplateSyntaxError(
            f"the tag {{% {name} %}} is not allowed (its output is unbounded)"
        )

    return compile_refused


def _bounded_engine() -> Engine:
    """An engine without loaders, autoescape off, whose built-in libraries
    lack `UNBOUNDED_TAGS` (each a tag that refuses to compile, naming
    itself) and `UNBOUNDED_FILTERS` (an unknown filter). It has no
    ``{% load %}`` libraries (``libraries`` empty): none of an installed
    app's tags or filters is reachable. Built on a copy of each built-in
    `Library`, so Django's own engines keep theirs; removing them, rather
    than inspecting a template's nodes and filter expressions, also keeps
    them out of ``{% filter %}`` and of any tag that applies filters."""
    engine = Engine(loaders=[], autoescape=False, libraries={})
    builtins = []
    for library in engine.template_builtins:
        bounded = Library()
        bounded.tags = {
            name: (_refused_tag(name) if name in UNBOUNDED_TAGS else tag)
            for name, tag in library.tags.items()
        }
        bounded.filters = {
            name: found
            for name, found in library.filters.items()
            if name not in UNBOUNDED_FILTERS
        }
        builtins.append(bounded)
    engine.template_builtins = builtins
    return engine


_ENGINE = _bounded_engine()
_FIELDS = ("subject", "body")

#: The tags a template may not use, refused when it is validated:
#: ``{% debug %}`` prints the whole context (and more), and ``{% include %}``
#: and ``{% extends %}`` always fail to render with an engine without
#: loaders.
_REFUSED_TAGS = {DebugNode: "debug", IncludeNode: "include", ExtendsNode: "extends"}


def _refused_tags(template) -> list[str]:
    """The names of `_REFUSED_TAGS` `template` uses, anywhere in it."""
    found = template.nodelist.get_nodes_by_type(tuple(_REFUSED_TAGS))
    return sorted({_REFUSED_TAGS[type(node)] for node in found})


def _address_of(user) -> str:
    """`user`'s email address: the field its model's ``EMAIL_FIELD`` names
    (``get_email_field_name``, ``"email"`` by default), ``""`` when it has
    none or it is empty."""
    return getattr(user, user.get_email_field_name(), None) or ""


def _name_of(user) -> str:
    """`user`'s ``get_full_name()`` where the model has one and it is not
    empty, else ``get_username()``."""
    full_name = getattr(user, "get_full_name", None)
    name = full_name() if callable(full_name) else ""
    return name or user.get_username()


class EmailKind:
    """``config`` is ``{"subject": ..., "body": ...}``, Django templates
    rendered without autoescape, without ``{% debug %}``, ``{% include %}``
    or ``{% extends %}``, and without the tags and filters whose output an
    argument makes unbounded (`UNBOUNDED_TAGS`, `UNBOUNDED_FILTERS`); mail
    goes to the recipient's address (their model's ``EMAIL_FIELD``)."""

    def validate(self, config) -> list[str]:
        if not isinstance(config, Mapping):
            return ["config must be an object with subject and body"]
        reasons = []
        for name in _FIELDS:
            value = config.get(name)
            if not isinstance(value, str):
                reasons.append(f"{name} must be a string template")
                continue
            try:
                template = _ENGINE.from_string(value)
            except TemplateSyntaxError as e:
                reasons.append(f"{name}: {e}")
                continue
            for tag in _refused_tags(template):
                reasons.append(f"{name}: the tag {{% {tag} %}} is not allowed")
        for extra in sorted(str(k) for k in config if k not in _FIELDS):
            reasons.append(f"{extra} is not allowed (only subject and body)")
        return reasons

    def deliver(self, action: Action) -> None:
        user = action.recipient
        address = _address_of(user)
        if not address:
            raise NoAddress(f"{user.get_username()} has no email address")
        # Copies: Django calls a callable it looks up, so `resource.clear`
        # would empty a mapping shared with the caller or another recipient.
        context = Context(
            {
                "resource": copy.deepcopy(action.resource),
                "href": action.href,
                "trigger": copy.deepcopy(action.trigger),
                "type_uri": action.type_uri,
                "recipient": {
                    "iri": action.recipient_iri,
                    "name": _name_of(user),
                },
            }
        )
        subject = _ENGINE.from_string(action.config["subject"]).render(context)
        body = _ENGINE.from_string(action.config["body"]).render(context)
        send_mail(
            re.sub(r"\s+", " ", subject).strip(),
            body,
            settings.DEFAULT_FROM_EMAIL,
            [address],
        )
