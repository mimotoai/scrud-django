"""Each API version documents itself, under any mount: its own OpenAPI
document (``info.version`` is the version label, its paths are its own
resources) and a docs page that names its own, nested, ``openapi.json``
(`tests.versioned_urls`: v1 at ``/v1/``, v2 at ``/x/v2/``)."""

import pytest
from django.contrib.auth.models import User
from django.urls import clear_url_caches

VERSIONED = pytest.mark.urls("tests.versioned_urls")


@pytest.fixture
def admin(client):
    client.force_login(
        User.objects.create(username="admin", is_staff=True, is_superuser=True)
    )
    return client


def _operation_ids(document):
    """Each operation's id, once: a route served for GET and HEAD is one
    ninja operation, which names both methods with one id, so HEAD is
    left out."""
    return [
        operation["operationId"]
        for item in document["paths"].values()
        for method, operation in item.items()
        if method != "head" and isinstance(operation, dict)
        if "operationId" in operation
    ]


@pytest.mark.django_db
@VERSIONED
def test_each_version_has_its_own_openapi(admin):
    v1 = admin.get("/v1/openapi.json")
    v2 = admin.get("/x/v2/openapi.json")
    assert (v1.status_code, v2.status_code) == (200, 200)
    v1, v2 = v1.json(), v2.json()
    assert (v1["info"]["version"], v2["info"]["version"]) == ("v1", "v2")
    assert all(path.startswith("/v1/") for path in v1["paths"])
    assert all(path.startswith("/x/v2/") for path in v2["paths"])
    assert "/x/v2/comments/" in v2["paths"]
    assert not any("/comments/" in path for path in v1["paths"])
    assert any(path.startswith("/v1/notes/") for path in v1["paths"])
    assert not any("/notes/" in path for path in v2["paths"])


@pytest.mark.django_db
@VERSIONED
def test_the_nested_docs_page_is_the_first_request(admin):
    # A fresh resolver, and so a fresh full-namespace cache: nothing has
    # been reversed or walked before the docs page asks for its own URLs.
    clear_url_caches()
    response = admin.get("/x/v2/docs")
    assert response.status_code == 200
    assert "/x/v2/openapi.json" in response.content.decode()


@pytest.mark.django_db
@VERSIONED
def test_operation_ids_are_unique_within_a_version(admin):
    for base in ("/v1/", "/x/v2/"):
        ids = _operation_ids(admin.get(f"{base}openapi.json").json())
        assert ids
        assert len(ids) == len(set(ids)), base


@pytest.mark.django_db
@pytest.mark.urls("tests.openapi_version_urls")
def test_ninjas_version_is_openapis_and_the_label_names_a_version(admin):
    # As in 0.18, api(version=...) is ninja's: OpenAPI's info.version of an
    # unversioned API in the namespace scrud. A version is named by `label`;
    # its info.version is the label unless ninja's `version` names another.
    from scrud_django.core.versions import versions
    from tests.openapi_version_urls import LABELLED, OVERRIDDEN, UNVERSIONED

    assert UNVERSIONED.urls_namespace == "scrud"
    assert UNVERSIONED.scrud_version is None
    assert UNVERSIONED.scrud_context.version is None
    assert "1.0.0" not in versions()
    assert (LABELLED.urls_namespace, OVERRIDDEN.urls_namespace) == (
        "scrud-oav-label",
        "scrud-oav-override",
    )
    assert OVERRIDDEN.scrud_version.label == "oav-override"
    documented = {}
    for base in ("/api/", "/oav-label/", "/oav-override/"):
        response = admin.get(f"{base}openapi.json")
        assert response.status_code == 200, base
        documented[base] = response.json()["info"]["version"]
    assert documented == {
        "/api/": "1.0.0",
        "/oav-label/": "oav-label",
        "/oav-override/": "4.5.6",
    }
