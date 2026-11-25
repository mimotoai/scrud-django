"""The README's "Versioned APIs" section shows tested code, and what it says
the versions serve is what they serve: its URLconf is
`tests.versioned_urls`, its canonical state and its legacy routes are
`tests.versioned`'s (as `tests/test_readme_own_models.py` pins the
own-models router), and its deprecation headers are those a deprecated
version answers with (`tests.deprecated_urls`, which deprecates its version
``old`` with the dates and links the README shows)."""

import difflib
import re
from pathlib import Path

import pytest
from django.contrib.auth.models import User

from .front_ends import split_links
from .models import Post

ROOT = Path(__file__).parent.parent


def _section():
    readme = (ROOT / "README.md").read_text()
    start = readme.index("\n## Versioned APIs\n")
    return readme[start : readme.index("\n## ", start + 1)]


def _blocks(language="python"):
    return re.findall(rf"```{language}\n(.*?)```", _section(), re.S)


def _lines(text, first, last=None):
    """The lines of `text` from the one starting with `first` (to the one
    starting with `last`, included, or to the end), blank lines skipped and
    trailing space stripped; indentation is pinned relative to `first`'s."""
    lines = text.splitlines()
    (start,) = [i for i, line in enumerate(lines) if line.lstrip().startswith(first)]
    indent = len(lines[start]) - len(lines[start].lstrip())
    found = []
    for line in lines[start:]:
        if line.strip():
            found.append(line[indent:].rstrip())
        if last is not None and line.lstrip().startswith(last):
            break
    return found


def _assert_shown(marker, module, first, last=None):
    (block,) = [block for block in _blocks() if marker in block]
    source = (Path(__file__).parent / module).read_text()
    shown = _lines(block, first, last)
    tested = _lines(source, first, last)
    diff = "\n".join(difflib.unified_diff(tested, shown, module, "README", lineterm=""))
    assert shown == tested, diff


def test_the_readme_versioned_urlconf_is_the_tested_one():
    _assert_shown("V0 = ninja.NinjaAPI(", "versioned_urls.py", "import ninja")


def test_the_readme_canonical_state_is_the_tested_one():
    _assert_shown(
        "def post_state(post):",
        "versioned.py",
        "def post_state(post):",
        "POST_WORKFLOW = functools.partial(",
    )


def test_the_readme_legacy_routes_are_the_tested_ones():
    _assert_shown("def legacy_posts(workflow):", "versioned.py", "#: The legacy body")


@pytest.fixture
def admin(client):
    client.force_login(
        User.objects.create(username="admin", is_staff=True, is_superuser=True)
    )
    return client


@pytest.fixture
def versioned(db):
    """`tests.versioned_urls` loaded, and the types its versions serve
    registered in the test's transaction, each for its version (an earlier
    test may have imported it, and its registrations been rolled back)."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(version=api.scrud_version.label)


@pytest.fixture
def deprecated(db):
    """`tests.deprecated_urls` loaded, its types registered likewise."""
    from tests.deprecated_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(version=api.scrud_version.label)


@pytest.mark.django_db
@pytest.mark.urls("tests.versioned_urls")
def test_the_versions_serve_what_the_readme_declares(admin, versioned):
    # One post, one row: v1 represents it as v1 does, v2 as v2 does, each
    # with the ETag of its own representation.
    post = Post.objects.create(title="First", body="text", rbac_context="")
    v1 = admin.get(f"/v1/posts/{post.pk}/")
    v2 = admin.get(f"/x/v2/posts/{post.pk}/")
    assert v1.status_code == v2.status_code == 200, (v1.content, v2.content)
    assert v1.json()["title"] == "First" and "headline" not in v1.json()
    assert v2.json()["headline"] == "First" and "title" not in v2.json()
    assert v1["ETag"] != v2["ETag"]
    # Each names its own generated documents, under its own mount.
    assert "/v1/type-documents/posts/json-schema/" in v1["Link"], v1["Link"]
    assert "/x/v2/type-documents/posts/json-schema/" in v2["Link"], v2["Link"]
    # The stored to-do lists under v2's own slug, tags added, notes removed
    # and comments added; folders carried forward.
    expected = {
        "/v1/todo-lists/": 200,
        "/x/v2/todo-items/": 200,
        "/x/v2/todo-lists/": 404,
        "/v1/tags/": 404,
        "/x/v2/tags/": 200,
        "/v1/notes/": 200,
        "/x/v2/notes/": 404,
        "/x/v2/comments/": 200,
        "/v1/folders/": 200,
        "/x/v2/folders/": 200,
    }
    answered = {path: admin.get(path).status_code for path in expected}
    assert answered == expected


@pytest.mark.django_db
@pytest.mark.urls("tests.deprecated_urls")
def test_the_deprecation_headers_are_the_readmes(admin, deprecated):
    (block,) = _blocks("text")
    shown = dict(line.split(": ", 1) for line in block.splitlines() if line)
    response = admin.get("/old/todo-lists/")
    assert response.status_code == 200, response.content
    assert response["Deprecation"] == shown["Deprecation"]
    assert response["Sunset"] == shown["Sunset"]
    # Appended after the relations the list already links.
    links = split_links(response["Link"])
    assert links[-2:] == split_links(shown["Link"]), response["Link"]
    assert len(links) > 2, response["Link"]
    current = admin.get("/new/todo-lists/")
    assert current.status_code == 200, current.content
    assert "Deprecation" not in current
