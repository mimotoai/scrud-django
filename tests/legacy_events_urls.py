"""A plain ``NinjaAPI`` (namespace ``legacy-events``, not scrud's) writing
the governed ``tests.Event`` through ``ModelWorkflow.write``: its update
(``POST /events/<pk>/``) sends an aware datetime and a decimal, which the
database reads back in UTC and at the field's scale. The workflow's state
is ``EventOut``'s JSON (``schema_out``), which represents each differently
from the values written."""

import datetime
import decimal

import ninja
from django.http import JsonResponse
from django.urls import path
from scoped_rbac import access

from scrud_django.exceptions import ScrudException
from scrud_django.ninja import workflow_check
from scrud_django.ninja.entry import entry

from .models import Event

EVENT = "tests://Event"


class EventIn(ninja.Schema):
    title: str = ""
    state: str = "draft"
    starts_at: datetime.datetime | None = None
    price: decimal.Decimal | None = None
    rbac_context: str = ""


class EventOut(ninja.Schema):
    id: int | None = None
    title: str
    state: str
    starts_at: datetime.datetime | None
    price: decimal.Decimal | None
    rbac_context: str


EVENT_WORKFLOW = workflow_check(EVENT, model=Event, schema_out=EventOut)

router = ninja.Router()
router.add_decorator(entry, mode="view")


@router.post("/{pk}/", url_name="event-detail", operation_id="legacy_event_update")
def update_event(request, pk: int, payload: EventIn):
    event = Event.objects.filter(pk=pk).first()
    if event is None:
        return JsonResponse({"error": "not_found", "message": "Not found."}, status=404)
    values = payload.model_dump(exclude_unset=True)

    def save():
        for name, value in values.items():
            setattr(event, name, value)
        event.save()
        return event

    try:
        saved = EVENT_WORKFLOW.write(request, instance=event, values=values, save=save)
    except access.AccessError as error:
        return JsonResponse({"error": error.code, "message": error.message}, status=403)
    except ScrudException as error:
        return JsonResponse(
            {"error": error.default_code, "message": str(error)},
            status=error.status_code,
        )
    return JsonResponse(EventOut.from_orm(saved).model_dump(mode="json"))


API = ninja.NinjaAPI(urls_namespace="legacy-events")
API.add_router("events/", router)

urlpatterns = [path("", API.urls)]
