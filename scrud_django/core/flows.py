"""Flows (#70): a domain-form ``WorkflowPolicy`` with an adopted revision,
and how a role grant's ``policy`` reference finds one.

A reference is a workflow URN (``Resource.urn``, exact) or a relative URI
of a ``WorkflowPolicy`` detail route of any scrud API, ninja or DRF,
unversioned or of any version (the path is resolved with Django's URL
resolver, so the mount and version do not matter, and only the route's key
is used). Anything else resolves to nothing."""

from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.db import router
from django.urls import Resolver404, resolve

from scrud_django.core.policy_revisions import _is_key, adopted_revision
from scrud_django.core.urns import is_workflow_urn
from scrud_django.models import Resource
from scrud_django.workflow import (
    STORED_POLICY_CACHE,
    WORKFLOW_POLICY_TYPE_URI,
    WorkflowPolicy,
    domain_entries,
    is_domain_form,
)

#: The name of a ``WorkflowPolicy`` detail route (``<slug>-detail``), whose
#: ``slug`` kwarg is the policy's key, in every scrud API and version.
DETAIL_ROUTE = "workflow-policies-detail"
#: A domain entry ending in one of these is a type family's prefix.
PREFIX_ENDINGS = ("/", "#")


@dataclass(frozen=True)
class Flow:
    """The stored domain policy `pk` (named `urn`) in effect: its adopted
    `revision` (number), compiled as `policy`."""

    pk: int
    urn: str
    policy: WorkflowPolicy
    revision: int


def resolve_reference(reference: object, using: str) -> Resource | None:
    """The stored ``WorkflowPolicy`` (read on database `using`) a grant's
    `reference` names, or ``None``: a workflow URN by ``Resource.urn``, a
    string starting ``/`` by the key of the ``WorkflowPolicy`` detail route
    its path resolves to; any other value, a route of another kind, and a
    key no policy has, resolve to nothing."""
    if not isinstance(reference, str):
        return None
    policies = Resource.objects.using(using).filter(
        resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI
    )
    if is_workflow_urn(reference):
        return policies.filter(urn=reference).first()
    if not reference.startswith("/") or reference.startswith("//"):
        return None
    try:
        match = resolve(urlsplit(reference).path)
    except (Resolver404, ValueError):
        return None
    key = match.kwargs.get("slug")
    if match.url_name != DETAIL_ROUTE or not _is_key(key):
        return None
    return policies.filter(pk=int(key)).first()


def flow_of(policy: Resource) -> Flow | None:
    """The `Flow` of the stored `policy`: ``None`` unless it is in the
    domain form with an adopted revision (a type-bound policy, or one with
    nothing adopted, is no flow)."""
    if not is_domain_form(policy.content):
        return None
    revision = adopted_revision(
        policy.pk, policy.content, router.db_for_write(Resource)
    )
    if revision is None:
        return None
    return Flow(
        pk=policy.pk,
        urn=policy.urn or policy.content.get("urn"),
        policy=STORED_POLICY_CACHE.get(policy, revision),
        revision=revision.content["revision"],
    )


def covers(policy_content: Mapping, type_iri: str) -> bool:
    """Whether the domain of the policy content `policy_content` has the
    type `type_iri`: an entry equal to it, or a family prefix (an entry
    ending in ``/`` or ``#``) it starts with. Without a domain, no."""
    for entry in domain_entries(policy_content):
        if entry == type_iri:
            return True
        if entry.endswith(PREFIX_ENDINGS) and type_iri.startswith(entry):
            return True
    return False
