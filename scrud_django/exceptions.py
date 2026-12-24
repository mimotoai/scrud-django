import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from django.urls import NoReverseMatch

#: Where a server error's message, which its answer leaves out, is logged.
errors_logger = logging.getLogger("scrud_django.errors")


def _drf_is_absent(error: ImportError) -> bool:
    """Whether `error` says DRF itself is not installed: a
    ``ModuleNotFoundError`` for ``rest_framework`` or one of its modules.
    Any other import error (a DRF that fails to import, a dependency of it
    missing) is not."""
    name = getattr(error, "name", None) or ""
    return isinstance(error, ModuleNotFoundError) and (
        name == "rest_framework" or name.startswith("rest_framework.")
    )


try:  # DRF's own classes when it is installed, so that ``isinstance`` holds.
    from rest_framework.exceptions import APIException as _APIException
    from rest_framework.exceptions import ErrorDetail as _ErrorBase

    class ScrudAPIException(_APIException):
        """The ``APIException`` that carries a scrud error
        (`scrud_django.drf.exceptions.as_drf`) through DRF's views and
        exception handlers, as ``.scrud``. Defined once, at import; ``None``
        when DRF is not installed."""

        def __init__(self, scrud):
            self.scrud = scrud
            self.status_code = scrud.status_code
            self.default_detail = scrud.default_detail
            self.default_code = scrud.default_code
            super().__init__(detail=scrud.detail, code=scrud.default_code)

except ImportError as error:  # scrud imports without DRF
    if not _drf_is_absent(error):
        raise
    _ErrorBase = str
    ScrudAPIException = None


class ErrorText(_ErrorBase):
    """A message with the ``code`` of the error that carries it: the type of a
    scrud error's ``detail``. DRF's ``ErrorDetail`` when DRF is installed, a
    ``str`` with a ``code`` otherwise."""

    code = None

    if _ErrorBase is str:

        def __new__(cls, string, code=None):
            self = super().__new__(cls, string)
            self.code = code
            return self

        def __eq__(self, other):
            # As DRF's ErrorDetail: the code is part of the value.
            result = super().__eq__(other)
            if result is NotImplemented or not result:
                return result
            return getattr(other, "code", self.code) == self.code

        def __ne__(self, other):
            result = self.__eq__(other)
            return result if result is NotImplemented else not result

        __hash__ = str.__hash__


#: The DRF names that moved to the DRF adapter, by their new module: their
#: names here are deprecated aliases for one release (`__getattr__`). A
#: project's ``REST_FRAMEWORK["EXCEPTION_HANDLER"]`` naming
#: ``scrud_django.exceptions.scrud_exception_handler`` still resolves (it
#: warns once); the setting's value is now
#: ``scrud_django.drf.exceptions.scrud_exception_handler``.
MOVED_TO_DRF = {
    "scrud_exception_handler": "scrud_django.drf.exceptions",
    "as_drf": "scrud_django.drf.exceptions",
    "drf_errors": "scrud_django.drf.exceptions",
    "DOCUMENT_RENDERERS": "scrud_django.drf.renderers",
}


def __getattr__(name):
    """A name in `MOVED_TO_DRF`: the object of its new module, with a
    ``DeprecationWarning`` (once). This module imports without DRF; those
    names need it."""
    if name in MOVED_TO_DRF:
        from scrud_django._aliases import moved_name

        return moved_name(globals(), name, MOVED_TO_DRF[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ScrudException(Exception):
    """A scrud error. It is neutral: no DRF. Its ``detail`` is a message
    carrying the class's ``default_code`` (`ErrorText`), so that any exception
    handler can render it and read its code. scrud's DRF views wrap it in an
    ``APIException`` (`scrud_django.drf.exceptions.as_drf`, through
    ``ScrudErrorsMixin``; a function view through
    `scrud_django.drf.exceptions.drf_errors`) before a handler sees it;
    `scrud_django.drf.exceptions.scrud_exception_handler` accepts either.
    The RFC 7807 body that handler sends is `response_data`, which may say
    more."""

    status_code = 500
    default_detail = "A server error occurred."
    default_code = "error"
    # The RFC 7807 members a subclass says more with; one left ``None`` is
    # left out of `response_data`.
    type: str | None = None
    title: str | None = None
    instance: str | None = None
    # Whether it stands for an error the DRF routes answer through scoped-rbac's
    # exception handler rather than scrud's own: while uniform errors are on, a
    # problem carrying scoped-rbac's problem-details Links
    # (``scoped_rbac.problems.PROBLEM_LINKS``); off, DRF's native body
    # (`native_response_data`) as ``application/json``.
    problem_links: bool = False
    # The headers its answer carries beyond the error's own (a 401's
    # ``WWW-Authenticate``, a 429's ``Retry-After``), on either front end. An
    # instance sets its own; the class's is never changed.
    answer_headers: dict[str, str] = {}

    def __init__(self, message=None):
        if message is None:
            message = self.default_detail
        self.detail = ErrorText(str(message), self.default_code)

    def __str__(self):
        return str(self.detail)

    def get_codes(self):
        return self.detail.code

    def get_full_details(self):
        """The message and its code, as DRF's ``APIException`` gives them for
        a message: ``{"message": ..., "code": ...}``."""
        return {"message": self.detail, "code": self.detail.code}

    def response_data(self, context):
        """Return RFC 7807 response data"""
        data = {}
        for property_name in ["type", "title", "detail", "instance"]:
            value = getattr(self, property_name)
            if value is not None:
                data[property_name] = str(value) if isinstance(value, str) else value
        return data


class JsonValidationError(ScrudException):
    status_code = 400
    default_detail = "Bad Request"
    default_code = "json_invalid"

    def __init__(self, json_schema_exc):
        super().__init__(json_schema_exc.message)
        self.type = "https://api.openteams.com/http-problem/json-invalid"
        self.title = "JSON Validation Error"
        self.exc = json_schema_exc

    def response_data(self, context):
        data = super().response_data(context)
        data["name"] = self.exc.name
        data["value"] = self.exc.value
        data["definition"] = self.exc.definition
        data["rule"] = self.exc.rule
        data["rule_definition"] = self.exc.rule_definition
        return data


class JsonSchemaInvalidError(ScrudException):
    """A JSON Schema that does not compile: refused when it is written, and
    refusing writes of its type when it is stored (validation fails closed)."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "json_schema_invalid"

    def __init__(self, message):
        super().__init__(message)
        self.type = "https://api.openteams.com/http-problem/json-schema-invalid"
        self.title = "Invalid JSON Schema"


class QueryParameterError(ScrudException):
    """A list's query parameters that cannot filter it
    (`scrud_django.core.lists.content_filtered`): ``errors`` maps each
    offending parameter to its messages. The DRF filter answers it as DRF's
    ``ValidationError`` of ``errors`` (code ``invalid``), a 400."""

    status_code = 400
    default_detail = "Invalid query parameters."
    default_code = "invalid"

    def __init__(self, errors):
        super().__init__()
        self.errors = errors

    def response_data(self, context):
        data = super().response_data(context)
        data["errors"] = self.errors
        return data


class ContentFilterError(QueryParameterError):
    """A list's query parameters that cannot filter it, raised by
    `scrud_django.core.lists.content_filtered`, as the DRF list route answers
    them: its filter (``scrud_django.drf.filters.ResourceContentFilter``) raises
    DRF's ``ValidationError`` of ``errors`` (code ``invalid``), which
    scoped-rbac's handler answers. While uniform errors are on, a validation
    problem (`response_data`: each message the canonical one of ``invalid``)
    with scoped-rbac's problem-details Links; off, DRF's native body
    (`native_response_data`) as ``application/json``."""

    problem_links = True

    def response_data(self, context):
        from scoped_rbac.problems import validation_problem

        return validation_problem(
            {
                key: [("invalid", None) for _ in messages]
                for key, messages in self.errors.items()
            }
        )

    def native_response_data(self):
        """The body DRF answers with uniform errors off: each parameter's
        messages."""
        return {key: list(messages) for key, messages in self.errors.items()}


class RequestFieldsInvalidError(ContentFilterError):
    """A request's fields that are refused: the studio's (a missing name, a
    value of the wrong type), or a checked create
    (``ModelWorkflow.save_checked``, ``.write``) naming a primary key the
    database assigns (stored or free), a key value its field cannot take,
    or the key of a stored row, which a create never updates, or a checked
    update naming a key of the row with a value its field cannot take, or
    with another value than the stored row's (``None`` included), before
    the save. 400,
    answered as DRF's ``ValidationError`` of ``errors`` (each field to its
    messages, code ``invalid``) was, as `ContentFilterError` answers it."""

    default_detail = "Invalid input."


class RbacContextInvalidError(ScrudException):
    """A request body whose ``rbac_context`` cannot be stored: an empty list
    (which would put the resource in no context), or a context longer than
    ``scrud_django.models.resource.MAX_CONTEXT_BYTES`` bytes of UTF-8."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "rbac_context_invalid"

    def __init__(self, message):
        super().__init__(message)
        self.type = "https://api.openteams.com/http-problem/rbac-context-invalid"
        self.title = "Invalid rbac_context"


class WorkflowPolicyInvalidError(ScrudException):
    """A ``WorkflowPolicy`` write that is refused, with the reason as
    ``detail``: the policy fails ``WorkflowPolicy``'s checks (for example a
    state condition that does not compile; the ``ImproperlyConfigured``
    message), names a context that is not a string, or would be a second
    stored policy for its type in its context. The reason is about the
    policy in the request body, which its writer sent."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "workflow_policy_invalid"

    def __init__(self, message):
        super().__init__(message)
        self.type = "https://api.openteams.com/http-problem/workflow-policy-invalid"
        self.title = "Invalid workflow policy"


class TypeDefinitionInvalidError(ScrudException):
    """A write of a runtime type definition that is refused, with the reason as
    ``detail``."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "type_definition_invalid"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = "https://api.openteams.com/http-problem/type-definition-invalid"
        self.title = "Invalid type definition"


class TypeFamilyInvalidError(ScrudException):
    """A write of a type family that is refused, with the reason as ``detail``."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "type_family_invalid"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = "https://api.openteams.com/http-problem/type-family-invalid"
        self.title = "Invalid type family"


class ActionPolicyInvalidError(ScrudException):
    """A write of an action policy that is refused, with the reason as ``detail``."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "action_policy_invalid"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = "https://api.openteams.com/http-problem/action-policy-invalid"
        self.title = "Invalid action policy"


class TypeInUseError(ScrudException):
    """A change to a type that resources or families still use: 409 Conflict, with
    the reason as ``detail``."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "type_in_use"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = "https://api.openteams.com/http-problem/type-in-use"
        self.title = "Type in use"


class TypeFamilyInUseError(ScrudException):
    """A change to a type family that types or resources still use: 409 Conflict,
    with the reason as ``detail``."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "type_family_in_use"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = "https://api.openteams.com/http-problem/type-family-in-use"
        self.title = "Type family in use"


class ResourceUrnTakenError(ScrudException):
    """A write of a resource whose URN another resource has: 409 Conflict,
    with the reason as ``detail``."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "resource_urn_taken"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = "https://api.openteams.com/http-problem/resource-urn-taken"
        self.title = "Resource URN taken"


class WorkflowPolicyInUseError(ScrudException):
    """A delete of a ``WorkflowPolicy`` that still has revisions
    (``WorkflowPolicyRevision`` resources), or of a domain-form one that
    stored roles' grants name: 409 Conflict, with the reason (how many
    revisions, or the roles' pks) as ``detail``."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "workflow_policy_in_use"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = "https://api.openteams.com/http-problem/workflow-policy-in-use"
        self.title = "Workflow policy in use"


class WorkflowPolicyRevisionInUseError(ScrudException):
    """A delete of the ``WorkflowPolicyRevision`` its policy adopts: 409
    Conflict, with the reason as ``detail``."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "workflow_policy_revision_in_use"

    def __init__(self, detail):
        super().__init__(detail)
        self.type = (
            "https://api.openteams.com/http-problem/workflow-policy-revision-in-use"
        )
        self.title = "Workflow policy revision in use"


class WorkflowRevisionStrandsError(ScrudException):
    """An adoption of a ``WorkflowPolicy`` revision (or of none: the settings
    default) that would leave instances of the policy's type in its context
    in no state, or in several, of the policy it puts in effect: 409
    Conflict (``scrud_django.core.adoption.check_adoption``). The body adds
    ``revision`` (the number adopted, ``None`` for the settings default),
    ``count`` (how many instances are stranded) and ``stranded`` (up to
    ``STRANDED_CAP`` of them, each a mapping naming one)."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "workflow_policy_revision_stranded"

    def __init__(
        self, *, revision: int | None, count: int, stranded: list[dict], detail: str
    ):
        super().__init__(detail)
        self.type = (
            "https://api.openteams.com/http-problem/workflow-policy-revision-stranded"
        )
        self.title = "Workflow revision would strand resources"
        self.revision = revision
        self.count = count
        self.stranded = stranded

    def response_data(self, context):
        data = super().response_data(context)
        data["revision"] = self.revision
        data["count"] = self.count
        data["stranded"] = [dict(entry) for entry in self.stranded]
        return data


@dataclass(frozen=True)
class UnmetRequirements:
    """The requirements of ``transition`` that a write's content does not meet,
    under one workflow (#73): each of ``requirements`` (at least one, kept
    as a tuple) is a ``TransitionRequirement.data()``. ``visible``
    (keyword-only, always said) is whether the writer may read where they
    come from: a visible entry names its ``transition`` (its ``policy`` and
    ``revision`` may be ``None``: a settings default, a legacy policy); a
    hidden one holds none of ``policy``, ``revision`` and ``transition``
    (all ``None``), so that nothing can tell them, and `data` names only the
    requirements. Raises ``ValueError`` for anything else."""

    policy: str | None
    revision: int | None
    transition: str | None
    requirements: tuple[Mapping, ...]
    visible: bool = field(kw_only=True)

    def __post_init__(self):
        object.__setattr__(self, "requirements", tuple(self.requirements))
        if not self.requirements:
            raise ValueError("An unmet requirements entry needs a requirement.")
        if self.visible:
            if self.transition is None:
                raise ValueError(
                    "A visible unmet requirements entry names its transition."
                )
        elif (self.policy, self.revision, self.transition) != (None, None, None):
            raise ValueError(
                "A hidden unmet requirements entry holds no policy, revision "
                "or transition."
            )

    def data(self) -> dict:
        data = {}
        if self.visible:
            data["policy"] = self.policy
            data["revision"] = self.revision
            data["transition"] = self.transition
        data["requirements"] = [dict(entry) for entry in self.requirements]
        return data


class WorkflowRequirementUnmetError(ScrudException):
    """A move whose requirements the write's content does not meet (#73): 400,
    with the unmet requirements' messages, joined with a space, as
    ``detail``. The body adds
    ``unmet``, one entry per workflow (`UnmetRequirements.data`), in the order
    given."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "workflow_requirement_unmet"

    def __init__(self, unmet: Sequence[UnmetRequirements]):
        """Raises ``ValueError`` for no entry: there is nothing to refuse
        for."""
        if not unmet:
            raise ValueError(
                "A WorkflowRequirementUnmetError needs an unmet requirements entry."
            )
        super().__init__(
            " ".join(
                requirement["message"]
                for entry in unmet
                for requirement in entry.requirements
            )
        )
        self.type = "https://api.openteams.com/http-problem/workflow-requirement-unmet"
        self.title = "The move's requirements are not met"
        self.unmet = tuple(unmet)

    def response_data(self, context):
        data = super().response_data(context)
        data["unmet"] = [entry.data() for entry in self.unmet]
        return data


class UIComponentNameTakenError(ScrudException):
    """A UI component whose ``name`` another component already has: names are
    unique site-wide."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_component_name_taken"

    def __init__(self, name):
        super().__init__(f"A UI component named {name!r} already exists.")
        self.type = "https://api.openteams.com/http-problem/ui-component-name-taken"
        self.title = "UI component name taken"


class UISelectorInvalidError(ScrudException):
    """A UI stylesheet rule whose selector does not parse."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_selector_invalid"

    def __init__(self, reason, rule=None):
        super().__init__(f"The stylesheet selector is invalid: {reason}")
        self.type = "https://api.openteams.com/http-problem/ui-selector-invalid"
        self.title = "UI selector invalid"
        # The field of the rule's selector, as JSON Schema's validation
        # errors name theirs (the UI shows the error beside that rule).
        self.name = f"rules[{rule}].select" if rule is not None else None

    def response_data(self, context):
        data = super().response_data(context)
        if self.name is not None:
            data["name"] = self.name
        return data


class UITemplateInvalidError(ScrudException):
    """A UI component whose template does not compile."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_template_invalid"

    def __init__(self, reason):
        super().__init__(f"The component template is invalid: {reason}")
        self.type = "https://api.openteams.com/http-problem/ui-template-invalid"
        self.title = "UI template invalid"


class UIStylesheetNameTakenError(ScrudException):
    """A UI stylesheet whose ``name`` another stylesheet in the same context
    already has."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_stylesheet_name_taken"

    def __init__(self, name, context):
        super().__init__(
            f"A UI stylesheet named {name!r} already exists in context {context!r}."
        )
        self.type = "https://api.openteams.com/http-problem/ui-stylesheet-name-taken"
        self.title = "UI stylesheet name taken"


class UILayerNameReservedError(ScrudException):
    """A UI item whose ``name`` has a prefix (``abc:``) that is not an
    installed UI layer's, or that names no item of that layer of its kind
    (and, for a stylesheet, ``applies_to``) for it to override. ``scrud:``,
    the built-ins' prefix, is never a layer's."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_layer_name_reserved"

    def __init__(self, name):
        super().__init__(
            f"The name {name!r} is reserved: a name with a prefix may only "
            "override an item of that kind that an installed UI layer has, and "
            "'scrud:' is reserved outright."
        )
        self.type = "https://api.openteams.com/http-problem/ui-layer-name-reserved"
        self.title = "UI layer name reserved"


class UICssNameTakenError(ScrudException):
    """A UI CSS item whose ``name`` another CSS item on the same branch
    already has."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_css_name_taken"

    def __init__(self, name):
        super().__init__(f"A UI CSS item named {name!r} already exists.")
        self.type = "https://api.openteams.com/http-problem/ui-css-name-taken"
        self.title = "UI CSS name taken"


class UICssInvalidError(ScrudException):
    """A UI CSS item whose text could end the page's ``<style>`` (it contains
    ``</style``)."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_css_invalid"

    def __init__(self):
        super().__init__("The CSS may not contain '</style'.")
        self.type = "https://api.openteams.com/http-problem/ui-css-invalid"
        self.title = "UI CSS invalid"


class UIJsNameTakenError(ScrudException):
    """A UI JS item whose ``name`` another JS item on the same branch already
    has."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_js_name_taken"

    def __init__(self, name):
        super().__init__(f"A UI JS item named {name!r} already exists.")
        self.type = "https://api.openteams.com/http-problem/ui-js-name-taken"
        self.title = "UI JS name taken"


class UIJsInvalidError(ScrudException):
    """A UI JS item whose text could end the page's ``<script>`` (it contains
    ``</script``)."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_js_invalid"

    def __init__(self):
        super().__init__("The JavaScript may not contain '</script'.")
        self.type = "https://api.openteams.com/http-problem/ui-js-invalid"
        self.title = "UI JS invalid"


class UIBranchInvalidError(ScrudException):
    """A UI branch write that is refused (a bad or taken name or prefix, a
    missing parent, a cycle of parents, a reserved ``main`` that is not as
    reserved), or a UI item naming a branch that does not exist, with the
    reason as ``detail``. `name` is the refused field, when it is one
    (``prefix``), as JSON Schema's errors name theirs: the UI shows the
    error beside it."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_branch_invalid"

    def __init__(self, reason, name=None):
        super().__init__(reason)
        self.type = "https://api.openteams.com/http-problem/ui-branch-invalid"
        self.title = "UI branch invalid"
        self.name = name

    def response_data(self, context):
        data = super().response_data(context)
        if self.name is not None:
            data["name"] = self.name
        return data


class UIBranchContextError(ScrudException):
    """A UI item whose ``rbac_context`` is not its authorizing context on its
    branch (`scrud_django.ui.branches.model.authorizing_context`): the one
    context its write is authorized in."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_branch_context"

    def __init__(self, expected):
        super().__init__(
            f"This item's rbac_context must be {expected!r}: on its branch, "
            "its write is authorized in that context."
        )
        self.type = "https://api.openteams.com/http-problem/ui-branch-context"
        self.title = "UI item in the wrong context for its branch"


class UIBranchUnavailableError(ScrudException):
    """A JSON list of UI items whose request selects a branch (the
    ``Scrud-UI-Branch`` header or the ``ui-branch`` parameter) that is
    refused: unknown, not readable by the requester, out of the tree of the
    URL's published branch, or pinned to a missing version. One answer for
    all, so that it tells nothing about a branch the requester may not
    see."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_branch_unavailable"

    def __init__(self, branch):
        super().__init__(
            f"The UI branch {branch!r} is not available here: it does not "
            "exist, you may not read it, or it is not in this URL's tree."
        )
        self.type = "https://api.openteams.com/http-problem/ui-branch-unavailable"
        self.title = "UI branch unavailable"


class UIStudioContextUnavailableError(ScrudException):
    """A studio sample or preview in a data context whose stylesheets the
    requester may not read (GET on UI stylesheets there). One answer for
    every refused context, so that it tells nothing of any."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_studio_context_unavailable"

    def __init__(self):
        super().__init__(
            "This data context is not available: you may not read its UI stylesheets."
        )
        self.type = (
            "https://api.openteams.com/http-problem/ui-studio-context-unavailable"
        )
        self.title = "Studio data context unavailable"


class UIStudioBranchReadOnlyError(ScrudException):
    """A studio write other than a revert naming a published branch
    (``main``, or one with a ``prefix``): the studio edits working branches
    only, so that changes reach a published branch by a push; it only
    reverts a published branch's own items. Refused before anything is
    written or dispatched."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_studio_branch_read_only"

    def __init__(self, branch):
        super().__init__(
            f"UI branch {branch!r} is published: the studio does not edit it "
            "(it only reverts its own items). Edit a working branch, then push it."
        )
        self.type = "https://api.openteams.com/http-problem/ui-studio-branch-read-only"
        self.title = "Studio branch read-only"


class UIStudioPreviewInvalidError(ScrudException):
    """A studio live preview whose ``request`` is not one: missing, not JSON
    the server can read (nested too deep for the parser too), not a JSON
    object, a field of the wrong shape, more than ``MAX_DRAFTS`` (50)
    drafts, or an ``after_push`` sent with drafts of its own (it previews
    the source's stored overrides alone)."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_studio_preview_invalid"

    def __init__(self, reason):
        super().__init__(f"The live preview request is invalid: {reason}")
        self.type = "https://api.openteams.com/http-problem/ui-studio-preview-invalid"
        self.title = "Studio preview request invalid"


class UIBranchInUseError(ScrudException):
    """A DELETE of a UI branch that other branches name as their parent:
    409 Conflict, naming them."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "ui_branch_in_use"

    def __init__(self, branch, children):
        names = ", ".join(map(repr, children))
        super().__init__(
            f"UI branch {branch!r} is the parent of {names}: delete or re-parent "
            "them first."
        )
        self.type = "https://api.openteams.com/http-problem/ui-branch-in-use"
        self.title = "UI branch in use"


class UIBranchVersionMissingError(ScrudException):
    """A version of a UI branch that is not stored
    (`scrud_django.ui.branches.versions.snapshot`)."""

    status_code = 404
    default_detail = "Not Found"
    default_code = "ui_branch_version_missing"

    def __init__(self, branch, number):
        super().__init__(f"UI branch {branch!r} has no version {number!r}.")
        self.type = "https://api.openteams.com/http-problem/ui-branch-version-missing"
        self.title = "UI branch version missing"


class UIPushConflictError(ScrudException):
    """A UI push whose source overrides items the target changed since
    (`scrud_django.ui.branches.sync.conflicts`): 409 Conflict, naming in
    ``detail`` and listing as ``conflicts`` (``{"kind", "key", "base",
    "current"}`` each) those on items the pusher may read in the target, and
    only counting the `unreadable` others (``unreadable_conflicts``).
    Nothing is written."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "ui_push_conflict"

    def __init__(self, conflicts, unreadable=0):
        self.conflicts = list(conflicts)
        self.unreadable = unreadable
        names = [f"{entry['kind']} {tuple(entry['key'])!r}" for entry in self.conflicts]
        if unreadable:
            names.append(f"and {unreadable} more you may not read")
        super().__init__(
            f"The target changed these items since the source overrode them: "
            f"{', '.join(names)}. Pull the source and resolve them, then push "
            "again."
        )
        self.type = "https://api.openteams.com/http-problem/ui-push-conflict"
        self.title = "UI push conflict"

    def response_data(self, context):
        data = super().response_data(context)
        data["conflicts"] = self.conflicts
        data["unreadable_conflicts"] = self.unreadable
        return data


class UIPushForbiddenError(ScrudException):
    """A UI push or restore that would write an item into the target that
    the pusher may not write there directly (the grant on the item's type in
    its authorizing context on the target): 403 Forbidden. Nothing is
    written."""

    status_code = 403
    default_detail = "Forbidden"
    default_code = "ui_push_forbidden"

    def __init__(self, kind, key):
        super().__init__(
            f"You may not write the {kind} {tuple(key)!r} into the target "
            "branch: a push needs, for each item, the grant a direct write of "
            "it there needs."
        )
        self.type = "https://api.openteams.com/http-problem/ui-push-forbidden"
        self.title = "UI push forbidden"


class UIPushAppliedError(ScrudException):
    """A DELETE of a UI push that is applied: an applied push is the record
    of a change to its target, and is kept (409 Conflict)."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "ui_push_applied"

    def __init__(self):
        super().__init__(
            "An applied UI push is a record of what it changed and cannot be deleted."
        )
        self.type = "https://api.openteams.com/http-problem/ui-push-applied"
        self.title = "UI push applied"


class UIHeaderInvalidError(ScrudException):
    """An HTML request whose fragment header (``Scrud-UI-Pointer``) is
    invalid."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_header_invalid"

    def __init__(self, header, reason):
        super().__init__(f"The {header} header is invalid: {reason}")
        self.type = "https://api.openteams.com/http-problem/ui-header-invalid"
        self.title = "UI header invalid"


class UIPointerNotFoundError(ScrudException):
    """A JSON Pointer (the studio's ``?pointer=``) that names no node a
    render of the resource has: a key or index the content or its schema
    lacks, or not a pointer."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "ui_pointer_not_found"

    def __init__(self, pointer):
        super().__init__(f"No node of this resource is at {pointer!r}.")
        self.type = "https://api.openteams.com/http-problem/ui-pointer-not-found"
        self.title = "UI pointer not found"


class RequestBodyMissingError(ScrudException):
    """A POST or PUT (or PATCH) with an empty body, or a body without a
    ``Content-Length`` (chunked), which DRF does not read. DRF reads either
    as ``{}``, which would create an empty resource or wipe the stored
    one."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "body_missing"

    def __init__(self, message=None):
        super().__init__(
            message
            if message is not None
            else "A POST or PUT needs a JSON object as its body, sent with a "
            "Content-Length header; this request has an empty body or no "
            "Content-Length."
        )
        self.type = "https://api.openteams.com/http-problem/body-missing"
        self.title = "Missing request body"


class RequestBodyTooDeepError(ScrudException):
    """A POST or PUT (or PATCH) body nested deeper than
    ``scrud_django.drf.mixins.MAX_BODY_DEPTH`` levels (objects and
    arrays; ``MARIADB_MAX_BODY_DEPTH`` on MariaDB): code that walks a body
    recursively (reversion's serializer, an operator) would fail on it with
    ``RecursionError``, and MariaDB would not store it, a 500."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "body_too_deep"

    def __init__(self, max_depth):
        super().__init__(
            f"A request body may be nested at most {max_depth} levels deep "
            "(objects and arrays)."
        )
        self.type = "https://api.openteams.com/http-problem/body-too-deep"
        self.title = "Request body too deeply nested"


class RequestBodyNulError(ScrudException):
    """A POST or PUT (or PATCH) body with a NUL character (``\\u0000``) in a
    string, key or value: PostgreSQL's ``jsonb`` cannot store one (a 500
    there, stored on SQLite), so it is refused on every database."""

    status_code = 400
    default_detail = "Bad Request"
    default_code = "body_nul_character"

    def __init__(self):
        super().__init__(
            "A request body may not contain a NUL character (\\u0000) in any "
            "string, key or value."
        )
        self.type = "https://api.openteams.com/http-problem/body-nul-character"
        self.title = "NUL character in request body"


class MethodNotAllowedError(ScrudException):
    """A write by a method its type does not serve (``TypeOptions.methods``,
    as `scrud_django.core.writes` refuses it): 405, answered as the DRF
    route answers the method (DRF's ``MethodNotAllowed``, through
    scoped-rbac's handler), with an ``Allow`` of the methods the route serves
    (`allow`, when given: ``answer_headers``). While uniform errors are on,
    scoped-rbac's problem (`response_data`: ``error_problem`` of a 405, whose ``detail`` is
    the reason phrase) with its problem-details Links; off, DRF's native
    body (`native_response_data`: ``Method "PUT" not allowed.``) as
    ``application/json``. The message (``detail``) is DRF's."""

    status_code = 405
    default_detail = "Method not allowed."
    default_code = "method_not_allowed"
    problem_links = True

    def __init__(self, method, allow: Sequence[str] = ()):
        super().__init__(f'Method "{method}" not allowed.')
        self.method = method
        if allow:
            # RFC 9110 (section 15.5.6): a 405 lists the methods the route
            # serves. On the instance: the class's dict is shared.
            self.answer_headers = {"Allow": ", ".join(allow)}

    def response_data(self, context):
        from scoped_rbac.problems import error_problem

        return error_problem(self.status_code, code=self.default_code)

    def native_response_data(self):
        """The body DRF answers with uniform errors off."""
        return {"detail": str(self.detail)}


class RequestBodyMalformedError(ScrudException):
    """A request body that is not JSON (or not in its charset), as the DRF
    routes answer it (DRF's ``ParseError``, through scoped-rbac's handler):
    400. While uniform errors are on, scoped-rbac's problem
    (`response_data`: ``error_problem`` of a 400 coded ``parse_error``,
    whose ``detail`` is the reason phrase) with its problem-details Links;
    off, DRF's native body (`native_response_data`) as ``application/json``.
    Its message is DRF's ``JSONParser``'s
    (`scrud_django.core.errors.parse_error_detail` gives it for a
    request)."""

    status_code = 400
    default_detail = "Malformed request."
    default_code = "parse_error"
    problem_links = True

    def response_data(self, context):
        from scoped_rbac.problems import error_problem

        return error_problem(self.status_code, code=self.default_code)

    def native_response_data(self):
        """The body DRF answers with uniform errors off."""
        return {"detail": str(self.detail)}


class RequestBodyMediaTypeError(ScrudException):
    """A request body of another media type than JSON (a form, text), as the
    DRF routes answer it (DRF's ``UnsupportedMediaType``, through
    scoped-rbac's handler): 415. While uniform errors are on, scoped-rbac's
    problem (`response_data`: ``error_problem`` of a 415 coded
    ``unsupported_media_type``, whose ``detail`` is DRF's message) with its
    problem-details Links; off, DRF's native body (`native_response_data`)
    as ``application/json``. `media_type` is the request's
    ``Content-Type``, as DRF names it."""

    status_code = 415
    default_detail = "Unsupported media type in request."
    default_code = "unsupported_media_type"
    problem_links = True

    def __init__(self, media_type):
        super().__init__(f'Unsupported media type "{media_type}" in request.')
        self.media_type = media_type

    def response_data(self, context):
        from scoped_rbac.problems import error_problem

        return error_problem(
            self.status_code, code=self.default_code, detail=str(self.detail)
        )

    def native_response_data(self):
        """The body DRF answers with uniform errors off."""
        return {"detail": str(self.detail)}


class RequestBodyNotAnObjectError(ScrudException):
    """A POST or PUT body that is not a JSON object (a list, a string, a
    number): a resource is one. Its body is the 400 the DRF routes answer
    for one (their serializer's ``ValidationError``, as scoped-rbac renders
    it): ``scoped_rbac.problems.validation_problem`` of a non-field
    ``invalid`` error, code ``invalid``."""

    status_code = 400
    default_detail = "Invalid input."
    default_code = "invalid"
    problem_links = True

    #: The message of the serializer's error (``SerializerMixin.to_internal_value``).
    native_message = "Expected a JSON object."

    def response_data(self, context):
        from scoped_rbac.problems import validation_problem

        return validation_problem({"": [("invalid", None)]})

    def native_response_data(self):
        """The body DRF answers with uniform errors off: its serializer's
        non-field error."""
        try:
            from rest_framework.settings import api_settings
        except ImportError:  # pragma: no cover - DRF is installed in the tests
            key = "non_field_errors"
        else:
            key = api_settings.NON_FIELD_ERRORS_KEY
        return {key: [self.native_message]}


class ResourceInUseError(ScrudException):
    """A DELETE of a resource that a resource type uses as its JSON Schema,
    JSON-LD context or indexing policy (``on_delete=PROTECT``): 409 Conflict,
    naming each type and what it uses the resource as (``used_by``). Type URIs
    are public metadata (the service catalog lists them)."""

    status_code = 409
    default_detail = "Conflict"
    default_code = "resource_in_use"

    # ResourceType's protecting foreign keys, as ``used_by`` names them.
    USES = {
        "schema_id": "schema",
        "context_id": "context",
        "indexing_policy_id": "indexing_policy",
    }

    def __init__(self, resource, resource_types):
        self.used_by = sorted(
            (
                {"resource_type": resource_type.type_uri, "as": use}
                for resource_type in resource_types
                for attname, use in self.USES.items()
                if getattr(resource_type, attname, None) == resource.pk
            ),
            key=lambda use: (use["resource_type"], use["as"]),
        )
        names = ", ".join(
            f"the {use['as'].replace('_', ' ')} of {use['resource_type']}"
            for use in self.used_by
        )
        super().__init__(
            f"This resource cannot be deleted while a resource type uses it: it "
            f"is {names or 'used by a resource type'}."
        )
        self.type = "https://api.openteams.com/http-problem/resource-in-use"
        self.title = "Resource in use"

    def response_data(self, context):
        data = super().response_data(context)
        data["used_by"] = self.used_by
        return data


class StoredPolicyReference:
    """A stored ``WorkflowPolicy`` resource, as a workflow error names it: by its
    detail URL, never its content, which a writer refused because of it may not
    be allowed to read. A revisioned policy's names the revision in effect,
    `revision` (the ``WorkflowPolicyRevision`` resource it adopts), by its
    number (`revision_number`)."""

    def __init__(self, resource, revision=None):
        self.resource = resource
        self.revision = revision

    @property
    def revision_number(self) -> int | None:
        """The number of the adopted revision, or ``None`` (a policy in the
        legacy form, or no revision given)."""
        if self.revision is None:
            return None
        return self.revision.content.get("revision")

    @property
    def urn(self) -> str | None:
        """The policy's URN (``Resource.urn``), or ``None`` (a policy stored
        before URNs, or a resource without one)."""
        return getattr(self.resource, "urn", None)

    def url(self, request=None):
        """The policy's detail URL (absolute given a `request`), on the API
        serving `request`, as `core.urls.type_reverse` links: within the
        URL namespace it was resolved under (a ninja API's
        ``urls_namespace``) first, else by the route's global name (the DRF
        routes'); within an API version, that version's route alone.
        ``None`` when none reverses."""
        from scrud_django.core.urls import type_reverse

        try:
            return type_reverse(
                self.resource.resource_type,
                "detail",
                key=self.resource.pk,
                request=request,
            )
        except NoReverseMatch:
            return None

    def _version(self):
        return (self.resource.pk, self.resource.etag)

    def __eq__(self, other):
        """Equal to a reference to the same version of the same stored
        policy: its pk and etag (two reads of an unchanged policy, as a
        checked and an unchecked decision of one write make). The revision
        is not compared: adopting another changes the policy's etag."""
        if not isinstance(other, StoredPolicyReference):
            return NotImplemented
        return self._version() == other._version()

    def __hash__(self):
        """By the policy's pk and its resource's ``etag``, which a save of
        that resource changes: do not hash a reference (keep it in a set, or
        as a dict key) whose resource will be saved again."""
        return hash((StoredPolicyReference, self._version()))

    def __repr__(self):
        number = self.revision_number
        if number is None:
            return f"StoredPolicyReference(pk={self.resource.pk!r})"
        return f"StoredPolicyReference(pk={self.resource.pk!r}, revision={number!r})"


class DefaultPolicyReference:
    """A settings default workflow policy
    (``SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]``), as a workflow error
    names it: by the type URI it is the default for, marked as the default,
    never by its content (its CEL conditions and transitions, some of which
    may be other roles'). The body gives it as `data`:
    ``{"resource_type": "<type URI>", "default": true}``."""

    def __init__(self, type_uri):
        self.type_uri = type_uri

    def data(self):
        return {"resource_type": self.type_uri, "default": True}

    def __eq__(self, other):
        return (
            isinstance(other, DefaultPolicyReference)
            and other.type_uri == self.type_uri
        )

    def __hash__(self):
        return hash((DefaultPolicyReference, self.type_uri))

    def __repr__(self):
        return f"DefaultPolicyReference({self.type_uri!r})"


class WorkflowTransitionError(ScrudException):
    status_code = 400
    default_detail = "Bad Request"
    default_code = "workflow_transition_invalid"
    title = "Invalid workflow transition"

    def __init__(
        self,
        policy,
        prior_state,
        proposed_state,
        message=None,
        reasons: Sequence[str] = (),
    ):
        """`policy` names the policy: a `StoredPolicyReference` (a stored
        policy), which the body gives as its URL, or a `DefaultPolicyReference`
        (a settings default), which the body gives as
        ``{"resource_type": ..., "default": true}``; ``None`` in a generic
        error. Any other value is given as it is. No policy the library raises
        an error for is embedded. ``detail`` is `message` (else the title);
        the body's ``detail`` is the policy reference when there is no
        `message`, as it has always been. `reasons` are the messages of the
        requester's ``scrud_workflow`` conditions that refused the
        transition (spec 2026-12-06, §4), the body's ``reasons`` when there
        are any (none: no ``reasons`` member, as before).

        Under a revisioned policy (a `StoredPolicyReference` with a
        `revision_number`), the message (and with it ``detail``) ends by
        naming the revision, and the body has its number as ``revision``."""
        self.detail_is_policy = message is None
        message = message if message is not None else self.title
        number = (
            policy.revision_number
            if isinstance(policy, StoredPolicyReference)
            else None
        )
        if number is not None:
            message = f"{message} (revision {number} of the workflow policy)"
        super().__init__(message)
        self.reasons = tuple(reasons)
        self.type = "http://api.openteams.com/http-problem/workflow-transition-invalid"
        self.policy = policy
        self.revision = number
        self.prior_state = prior_state
        self.proposed_state = proposed_state
        self.message = message

    def policy_data(self, context):
        if isinstance(self.policy, StoredPolicyReference):
            request = context.get("request") if isinstance(context, dict) else None
            return self.policy.url(request)
        if isinstance(self.policy, DefaultPolicyReference):
            return self.policy.data()
        return self.policy

    def response_data(self, context):
        data = super().response_data(context)
        if self.detail_is_policy:
            data["detail"] = self.policy_data(context)
        data["policy"] = self.policy_data(context)
        if self.revision is not None:
            data["revision"] = self.revision
        data["prior_state"] = self.prior_state
        data["proposed_state"] = self.proposed_state
        data["message"] = self.message
        if self.reasons:
            data["reasons"] = list(self.reasons)
        return data


class HiddenWorkflowTransitionError(WorkflowTransitionError):
    """A workflow error under a stored policy the requester may not read: the
    same status, ``type`` and ``title``, a generic message, and no policy,
    states or reasons (a reason would tell what the requester may not
    read)."""

    MESSAGE = (
        "The request is not allowed by a workflow policy that applies to this resource."
    )

    def __init__(self):
        super().__init__(None, None, None, message=self.MESSAGE)


class WorkflowInvalidInitialStateError(WorkflowTransitionError):
    def __init__(self, policy, proposed_state):
        super().__init__(
            policy,
            None,
            proposed_state,
            message="The request is not a valid initial state.",
        )


class WorkflowInvalidStateError(WorkflowTransitionError):
    def __init__(self, policy):
        super().__init__(
            policy, None, None, message="The request does not match a valid state"
        )


class WorkflowAmbiguousStateError(WorkflowInvalidStateError):
    """Content that meets the conditions of more than one state of a policy
    (`matching_states`, sorted): its state would depend on the order of the
    conditions, which a JSON column does not keep (PostgreSQL's ``jsonb`` and
    MySQL's JSON reorder an object's keys). The request's content (or, when
    `stored`, the stored content a write replaces) is refused. Its ``type``
    is the other workflow errors' (``workflow-transition-invalid``); the
    body adds ``matching_states``. Like them it becomes a
    `HiddenWorkflowTransitionError`, which names no state, for a requester
    who may not read the policy or the stored resource."""

    def __init__(self, policy, matching_states, stored=False):
        self.matching_states = sorted(matching_states)
        names = ", ".join(repr(state) for state in self.matching_states)
        content = "The stored resource" if stored else "The request"
        WorkflowTransitionError.__init__(
            self,
            policy,
            None,
            None,
            message=(
                f"{content} meets the conditions of more than one workflow "
                f"state ({names}); a state's condition must exclude the others'."
            ),
        )
        self.stored = stored

    def response_data(self, context):
        data = super().response_data(context)
        data["matching_states"] = list(self.matching_states)
        return data


class CheckedBodyMismatch(ScrudException):
    """A checked save (``ModelWorkflow.save_checked``, ``.write``) whose
    `save` wrote other content than the workflow check authorized: a field
    the checked values name holds another value in the saved row (compared
    as the field stores both, by ``==`` of the prepared values: a JSON
    field's ``1``, ``1.0`` and ``true`` are one value, follow-up
    ``checked-write-json-equality``), or the saved row takes other
    transitions than the authorized ones.

    A create's save must also return a row it inserted: one of the
    workflow's own concrete model, with a ``post_save`` with ``created``
    for its key. It is this error too when the save returned a row it
    updated (one whose key `values` does not name, else that key was
    stored concurrently, the client's 400), inserted an instance of
    another model (a subclass's included), or wrote by a means that sends
    no ``post_save`` (a queryset ``update``, ``bulk_create``, raw SQL). A
    save that inserts the key `values` names by such a means and then
    saves that row again cannot be told from the concurrent write: the
    client's 400, not this error.

    What a checked save guarantees is that the
    checked values are saved, field by field as the field stores them, and
    that the transitions are the authorized ones. `checked` and `saved` are
    the workflow states (the check's proposed state, and the saved row's),
    for diagnosis: they are not what is compared. The write is rolled back
    and nothing is sent. It is the route's error (its `save`, or a
    ``Model.save`` override, writing what was not checked), not the
    client's: a 500.

    Its `diagnosis` names the model, the primary key, the type IRI and the
    fields that differ (none when only the transitions differ), not their
    values: it is for the server's log, and is kept apart. Where it is
    raised (``ModelWorkflow.save_checked``), the diagnosis is logged once at
    ERROR on ``scrud_django.errors``, whether a handler answers the error
    or it escapes as a 500. Its ``detail``, ``str()`` of it and DRF's view
    of it (``as_drf``, DRF's own exception handler) are the generic
    `default_detail`, and its ``args`` hold only that (so ``repr()`` shows
    no more), so a route answering ``str(e)`` or logging ``repr(e)``
    reveals nothing, and
    `response_data`, which scrud's error handlers answer with (ninja's,
    DRF's ``scrud_exception_handler`` and the UI's notices), answers it as
    the problem's ``detail``."""

    status_code = 500
    default_detail = "The save wrote other content than the workflow check authorized."
    default_code = "checked_body_mismatch"
    title = "Checked body mismatch"

    def __init__(self, diagnosis=None, *, checked=None, saved=None):
        super().__init__()
        # BaseException.__new__ recorded the diagnosis in ``args``, which
        # ``repr()`` shows: keep it to the generic detail. (Pickling rebuilds
        # the error from ``args`` and restores `diagnosis` from its dict.)
        self.args = (self.default_detail,)
        self.diagnosis = self.default_detail if diagnosis is None else str(diagnosis)
        self.checked = checked
        self.saved = saved
