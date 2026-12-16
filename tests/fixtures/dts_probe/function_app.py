from datetime import timedelta

import azure.durable_functions as df
import azure.functions as func

app = df.DFApp(http_auth_level=func.AuthLevel.ANONYMOUS)


@app.route(route="health", methods=["GET"])
def health(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse("ok", status_code=200)


@app.route(route="start", methods=["POST"])
@app.durable_client_input(client_name="client")
async def start_probe(req: func.HttpRequest, client: df.DurableOrchestrationClient) -> func.HttpResponse:
    instance_id = await client.start_new("event_timer_probe")
    return client.create_check_status_response(req, instance_id)


@app.orchestration_trigger(context_name="context")
def event_timer_probe(context: df.DurableOrchestrationContext):
    timer_task = context.create_timer(context.current_utc_datetime + timedelta(seconds=15))
    event_task = context.wait_for_external_event("continue")
    context.set_custom_status({"timerScheduled": True, "timerFired": False})
    yield context.task_any([event_task, timer_task])
    if timer_task.is_completed:
        context.set_custom_status({"timerScheduled": True, "timerFired": True})
        yield event_task
        event_data = event_task.result
    else:
        event_data = event_task.result
        yield timer_task
        context.set_custom_status({"timerScheduled": True, "timerFired": True})
    return {"event": event_data, "timerScheduled": True, "timerFired": True}
