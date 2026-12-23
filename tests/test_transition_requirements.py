"""A transition's requirements (#73): ``requires`` in a workflow policy, the
conditions the content of a move must meet, each with its author's message."""

import logging

import pytest
from django.core.exceptions import ImproperlyConfigured

from scrud_django.exceptions import (
    UnmetRequirements,
    WorkflowRequirementUnmetError,
)
from scrud_django.models import Resource
from scrud_django.workflow import (
    TransitionRequirement,
    WorkflowPolicy,
    requirement_conditions,
)

from .test_flow_writes import REVIEW
from .test_policy_revisions import (
    POLICY_INVALID,
    TODO,
    a_policy,
    admin,
    draft,
    post_policy,
    put_policy,
)

CHECKED = {
    "if": "checked == true",
    "message": "Check every item before submitting.",
    "name": "checked",
}
SIGNED = {"if": "signed == true", "message": "Sign before submitting."}


def review(requires):
    """`REVIEW` with `requires` on ``submit``."""
    submit = dict(REVIEW["transitions"]["submit"], requires=requires)
    return dict(REVIEW, transitions=dict(REVIEW["transitions"], submit=submit))


def test_requirement_conditions_skip_malformed_parts():
    good = [CHECKED, SIGNED]
    content = {
        "transitions": {
            "submit": {"requires": ["no", {"if": "a"}, *good, dict(SIGNED, x="")]},
            "approve": {"requires": "not a list"},
            "reject": "not an object",
            "reopen": {},
        }
    }
    assert requirement_conditions(content) == [
        ("requirement 'checked' of transition 'submit'", "checked == true"),
        ("requirement 4 of transition 'submit'", "signed == true"),
    ]
    assert requirement_conditions({"transitions": []}) == []
    assert requirement_conditions({}) == []


def test_requirements_compiled():
    policy = WorkflowPolicy(review([CHECKED, SIGNED]))
    assert policy.requirements["submit"] == (
        TransitionRequirement(
            condition="checked == true",
            message="Check every item before submitting.",
            name="checked",
            position=1,
        ),
        TransitionRequirement(
            condition="signed == true",
            message="Sign before submitting.",
            position=2,
        ),
    )
    assert policy.requirements["submit"][1].name is None
    assert "approve" not in policy.requirements
    assert [r.data() for r in policy.requirements["submit"]] == [
        {"name": "checked", "message": "Check every item before submitting."},
        {"message": "Sign before submitting."},
    ]


def test_empty_requires_is_no_entry():
    assert WorkflowPolicy(review([])).requirements == {}


def test_unmet_in_order():
    policy = WorkflowPolicy(review([CHECKED, SIGNED]))
    content = {"step": "awaiting_approval", "checked": False, "signed": False}
    assert (
        policy.unmet_requirements("submit", content) == (policy.requirements["submit"])
    )
    content.update(checked=True, signed=True)
    assert policy.unmet_requirements("submit", content) == ()


def test_missing_field_is_unmet_and_logged(caplog):
    policy = WorkflowPolicy(review([CHECKED, SIGNED]))
    content = {"step": "awaiting_approval", "signed": True}
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        unmet = policy.unmet_requirements("submit", content)
    assert unmet == policy.requirements["submit"][:1]
    [record] = [r for r in caplog.records if r.name == "scrud_django.workflow"]
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert "'submit'" in message
    assert "'checked'" in message
    assert "checked == true" in message


def test_non_boolean_is_unmet_and_logged_by_position(caplog):
    policy = WorkflowPolicy(review([{"if": "title", "message": "Title it."}]))
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        unmet = policy.unmet_requirements("submit", {"title": "x"})
    assert unmet == policy.requirements["submit"]
    assert "Requirement 1 " in caplog.text


@pytest.mark.parametrize("content", [None, [], "checked"])
def test_content_that_is_not_an_object_meets_nothing(content):
    policy = WorkflowPolicy(review([CHECKED, {"if": "true", "message": "m"}]))
    assert (
        policy.unmet_requirements("submit", content) == (policy.requirements["submit"])
    )


@pytest.mark.parametrize(
    "transition",
    ["__SAME_STATE__", "__INITIALIZE__", "__OVERRIDE__", "__LEAVE__", "nope"]
    + ["approve"],
)
def test_reserved_and_unknown_transitions_have_none(transition):
    policy = WorkflowPolicy(review([CHECKED]))
    assert policy.unmet_requirements(transition, {}) == ()


@pytest.mark.parametrize(
    "requires",
    [
        {},
        None,
        ["x"],
        [{"message": "m"}],
        [{"if": "true"}],
        [{"if": 1, "message": "m"}],
        [{"if": "true", "message": ""}],
        [{"if": "true", "message": 1}],
        [{"if": "true", "message": "m", "name": 3}],
        [{"if": "true", "message": "m", "name": None}],
        [
            {"if": "true", "message": "m", "name": "a"},
            {"if": "false", "message": "n", "name": "a"},
        ],
        [{"if": "true", "message": "m", "when": "x"}],
        [{"if": "checked ==", "message": "m"}],
    ],
)
def test_malformed_requires_refused(requires):
    with pytest.raises(ImproperlyConfigured, match="'submit'"):
        WorkflowPolicy(review(requires))


def policy_body(requires):
    return dict(review(requires), resource_type=TODO)


def assert_refused(response):
    assert response.status_code == 400, response.content
    body = response.json()
    assert body["type"] == POLICY_INVALID
    assert "'submit'" in str(body["detail"])


@pytest.mark.django_db
def test_policy_write_refuses_malformed_requires(front_end):
    client = admin()
    assert_refused(post_policy(client, front_end, policy_body({})))
    malformed = [{"if": "checked == true"}]
    assert_refused(post_policy(client, front_end, policy_body(malformed)))

    created = post_policy(client, front_end, policy_body([CHECKED, SIGNED]))
    assert created.status_code == 201, created.content
    read = client.get(created["Location"])
    assert read.json()["transitions"] == review([CHECKED, SIGNED])["transitions"]

    policy = Resource.objects.get(content__resource_type=TODO)
    assert_refused(
        put_policy(client, front_end, policy, **policy_body(malformed)),
    )


@pytest.mark.django_db
def test_revision_write_checks_requires(front_end):
    client = admin()
    policy = a_policy(front_end)
    assert_refused(draft(client, front_end, policy, 1, **review([{"if": "true"}])))
    drafted = draft(client, front_end, policy, 1, **review([CHECKED]))
    assert drafted.status_code == 201, drafted.content
    read = client.get(drafted["Location"])
    assert read.json()["transitions"] == review([CHECKED])["transitions"]


def test_unmet_problem_body():
    error = WorkflowRequirementUnmetError(
        [
            UnmetRequirements(
                "urn:scrud:workflow:tests:review",
                2,
                "submit",
                ({"name": "checked", "message": "A."}, {"message": "B."}),
                visible=True,
            ),
            UnmetRequirements(None, None, None, ({"message": "C."},), visible=False),
        ]
    )
    assert error.status_code == 400
    assert error.get_codes() == "workflow_requirement_unmet"
    assert error.response_data({}) == {
        "type": "https://api.openteams.com/http-problem/workflow-requirement-unmet",
        "title": "The move's requirements are not met",
        "detail": "A. B. C.",
        "unmet": [
            {
                "policy": "urn:scrud:workflow:tests:review",
                "revision": 2,
                "transition": "submit",
                "requirements": [
                    {"name": "checked", "message": "A."},
                    {"message": "B."},
                ],
            },
            {"requirements": [{"message": "C."}]},
        ],
    }


# A requirement calling functions the workflow's CEL environment does not
# have (it registers none): it would compile unchecked, and never be met.
UNKNOWN_FUNCTIONS = [
    {"if": "changed(stored, proposed)", "message": "Change something."},
    {"if": "checked.isTicked()", "message": "Tick it."},
    {"if": "checked == true && nope(signed)", "message": "Nope."},
]


@pytest.mark.parametrize("requirement", UNKNOWN_FUNCTIONS)
def test_unknown_function_refused(requirement):
    """A requirement's ``if`` is type-checked with every name it reads
    declared as a property: a name still unresolved is a function the
    environment lacks, refused, naming it."""
    with pytest.raises(ImproperlyConfigured, match="'submit'") as refused:
        WorkflowPolicy(review([requirement]))
    assert "function" in str(refused.value)


@pytest.mark.parametrize(
    "condition",
    [
        "has(review.decision) && review.decision == 'approve'",
        "size(items) > 0 && items.all(i, has(i.answer))",
        "title.startsWith('t') || int(count) >= 2 || rbac_context in ['a']",
        "!(flag == true) && string(n) != '' && title.matches('^x')",
    ],
)
def test_known_functions_and_has_compile(condition):
    policy = WorkflowPolicy(review([{"if": condition, "message": "m"}]))
    assert policy.requirements["submit"][0].condition == condition


@pytest.mark.django_db
def test_policy_and_revision_writes_refuse_unknown_functions(front_end):
    client = admin()
    unknown = [UNKNOWN_FUNCTIONS[0]]
    response = post_policy(client, front_end, policy_body(unknown))
    assert_refused(response)
    assert "changed" in str(response.json()["detail"])
    policy = a_policy(front_end)
    response = draft(client, front_end, policy, 1, **review(unknown))
    assert_refused(response)
    assert "changed" in str(response.json()["detail"])


def test_unmet_entry_invariants():
    """An entry has requirements; a hidden one holds nothing naming where
    they come from (so nothing can leak it), a visible one its transition;
    `visible` is always said."""
    requirements = ({"message": "A."},)
    with pytest.raises(TypeError):
        UnmetRequirements("urn:x", 1, "park", requirements)  # visible unsaid
    with pytest.raises(ValueError, match="requirement"):
        UnmetRequirements("urn:x", 1, "park", (), visible=True)
    with pytest.raises(ValueError, match="requirement"):
        UnmetRequirements(None, None, None, [], visible=False)
    for identity in (("urn:x", None, None), (None, 1, None), (None, None, "park")):
        with pytest.raises(ValueError, match="hidden"):
            UnmetRequirements(*identity, requirements, visible=False)
    with pytest.raises(ValueError, match="transition"):
        UnmetRequirements("urn:x", 1, None, requirements, visible=True)
    # A visible entry of a settings default names no policy or revision.
    visible = UnmetRequirements(None, None, "park", [{"message": "A."}], visible=True)
    assert visible.requirements == ({"message": "A."},)
    assert isinstance(visible.requirements, tuple)


def test_unmet_error_needs_an_entry():
    with pytest.raises(ValueError, match="entry"):
        WorkflowRequirementUnmetError([])
