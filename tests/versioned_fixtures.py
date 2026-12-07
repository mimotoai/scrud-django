"""Fixtures and helpers the versioned test modules share
(`tests.versioned_urls`: v0 at ``/v0/``, v1 at ``/v1/``, v2 at ``/x/v2/``).

A test module imports these from here, never from another test module, so
one that needs no DRF imports nothing that does (the no-DRF run,
``SCRUD_TEST_NO_DRF=1``)."""

import json
from urllib.parse import urlsplit

import pytest
from django.test import RequestFactory

from scrud_django.core.signals import scrud_post_delete, scrud_post_save
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)
from scrud_django.workflow import WORKFLOW_POLICY_TYPE_URI

from .front_ends import HSR_REL, split_links
from .versioned import POST, POST_POLICY

VERSIONED = pytest.mark.urls("tests.versioned_urls")

#: Each scrud version's base URL, and its names of the post's title and
#: state (v0 writes the model's own names).
BASES = {"v1": "/v1/", "v2": "/x/v2/"}
FIELDS = {"v1": ("title", "state"), "v2": ("headline", "status")}
#: May read posts and the stored policy (so a refused transition names it
#: and its states, else the error is hidden).
READ = {"http.GET": [POST, f"{POST}/list", WORKFLOW_POLICY_TYPE_URI]}
#: Every mount of `tests.versioned_urls` a link could point into.
MOUNTS = ("/v0/", "/v1/", "/x/v2/")


@pytest.fixture
def served(db):
    """`tests.versioned_urls` loaded, and the types its versions serve
    registered in the test's transaction, each for its version, in its
    order (`tests.test_versioned_api.served`)."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(label=api.scrud_version.label)


@pytest.fixture
def post_policy(db):
    """`tests.versioned.POST_POLICY` stored: in context "a", a draft is
    published only with a title."""
    workflow_policy_resource_type()
    return ResourceRegistration.register(POST_POLICY, "workflow-policies")


@pytest.fixture
def received():
    """Every ``scrud_post_save`` and ``scrud_post_delete`` of a post sent
    while the test runs, as keyword dicts."""
    sent = []

    def receiver(sender, **kwargs):
        if kwargs.get("resource_type_uri") == POST:
            sent.append(kwargs)

    for signal in (scrud_post_save, scrud_post_delete):
        signal.connect(receiver, weak=False, dispatch_uid="test-v0-writes")
    yield sent
    for signal in (scrud_post_save, scrud_post_delete):
        signal.disconnect(dispatch_uid="test-v0-writes")


def _body(version, title, state):
    """A post's body in `version`'s names, in context "a"."""
    title_field, state_field = FIELDS[version]
    return {title_field: title, state_field: state, "rbac_context": "a"}


def _v0_workflow():
    """The ``ModelWorkflow`` of `tests.versioned_urls`' legacy ``V0`` API."""
    from tests.versioned_urls import V0_POST_WORKFLOW

    return V0_POST_WORKFLOW


def _request(user, method):
    """A `method` request of `user` to the legacy API, as a hand-written
    route gets it."""
    request = getattr(RequestFactory(), method)("/v0/posts/")
    request.user = user
    # As Django's test client does: the session's CSRF check passes.
    request._dont_enforce_csrf_checks = True
    return request


def _updater(post, values):
    """A save that sets `values` on `post` and saves it, as a hand-written
    route's does."""

    def save():
        for name, value in values.items():
            setattr(post, name, value)
        post.save()
        return post

    return save


def _assert_in(base, urls):
    """Every one of `urls` starts with `base` and names no other mount."""
    urls = list(urls)
    assert urls, base
    own = base.removeprefix("http://testserver")
    for url in urls:
        assert url.startswith(base), (base, url)
        rest = url.removeprefix(base)
        for mount in MOUNTS:
            if mount != own:
                assert mount not in rest, (base, url)


def _link_targets(response):
    """The targets of `response`'s ``Link``, by relation."""
    links = {}
    for link in split_links(response["Link"]):
        rel = link.split('rel="', 1)[1].split('"', 1)[0]
        links[rel] = link[1 : link.index(">")]
    return links


def _targets(document):
    """Every link target in the HTTP Schema Resource `document` (each
    ``href`` and ``$ref`` value), however nested."""
    if isinstance(document, dict):
        for key, value in document.items():
            if key in ("href", "$ref") and isinstance(value, str):
                yield value
            else:
                yield from _targets(value)
    elif isinstance(document, list):
        for value in document:
            yield from _targets(value)


def _walk_hsr(client, base, response):
    """The HTTP Schema Resource `response` links to, fetched, and every
    link target in it: this server's in `base`, each answering 200."""
    target = _link_targets(response)[HSR_REL]
    _assert_in(base, [target])
    document = client.get(target)
    assert document.status_code == 200, (target, document.content)
    targets = list(_targets(json.loads(document.content)))
    # Every target is absolute: this server's are the version's; another's
    # (the problem details' schema and context) is no route of this server.
    assert all(urlsplit(url).scheme for url in targets), targets
    local = [url for url in targets if url.startswith("http://testserver/")]
    if local:
        _assert_in(base, local)
    for url in set(local):
        assert client.get(url).status_code == 200, url
    return local
