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
from django.template import Context, Engine, TemplateSyntaxError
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


_ENGINE = Engine(loaders=[], autoescape=False)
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


class EmailKind:
    """``config`` is ``{"subject": ..., "body": ...}``, Django templates
    rendered without autoescape, without ``{% debug %}``, ``{% include %}``
    or ``{% extends %}``; mail goes to the recipient's address."""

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
        if not user.email:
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
                    "name": user.get_full_name() or user.get_username(),
                },
            }
        )
        subject = _ENGINE.from_string(action.config["subject"]).render(context)
        body = _ENGINE.from_string(action.config["body"]).render(context)
        send_mail(
            re.sub(r"\s+", " ", subject).strip(),
            body,
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
        )
