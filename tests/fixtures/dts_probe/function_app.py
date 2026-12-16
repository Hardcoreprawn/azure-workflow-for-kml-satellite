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
    event_data = yield context.wait_for_external_event("continue")
    yield context.create_timer(context.current_utc_datetime + timedelta(seconds=2))
    return {"event": event_data, "timerFired": True}
