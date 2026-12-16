#!/usr/bin/env bash
set -euo pipefail

if (($# == 0)); then
  echo "Usage: scripts/local_dts_env.sh command [args...]" >&2
  exit 2
fi

project="${COMPOSE_PROJECT_NAME:-canopex-dev}"
compose_file="${COMPOSE_FILE:-docker-compose.yml}"
compose=(docker compose --file "$compose_file" --project-name "$project")
scheduler_id="$("${compose[@]}" ps -q durable-task-scheduler)"
azurite_id="$("${compose[@]}" ps -q azurite)"
if [[ -z "$scheduler_id" || -z "$azurite_id" ]]; then
  echo "ERROR: local Azurite and DTS services must be running in Compose project $project." >&2
  echo "Start emulator-only services with: docker compose up -d azurite durable-task-scheduler init-storage" >&2
  exit 1
fi
for service_id in "$scheduler_id" "$azurite_id"; do
  if [[ "$(docker inspect --format '{{.State.Running}}' "$service_id")" != "true" ]]; then
    echo "ERROR: required local emulator service is not running in Compose project $project." >&2
    exit 1
  fi
done

network="${project}_default"
attached=0
container_id=""
cleanup() {
  result=$?
  trap - EXIT
  if [[ "$attached" == 1 ]]; then
    docker network disconnect "$network" "$container_id" || result=1
  fi
  exit "$result"
}
trap cleanup EXIT

if [[ -f /.dockerenv ]]; then
  container_id="$(docker inspect --format '{{.Id}}' "$(hostname)")"
  docker network inspect "$network" >/dev/null
  members="$(docker network inspect --format '{{range $id, $container := .Containers}}{{$id}}{{"\n"}}{{end}}' "$network")"
  if ! grep -Fxq "$container_id" <<<"$members"; then
    docker network connect "$network" "$container_id"
    attached=1
  fi
  azurite_host=azurite
  blob_port=10000
  queue_port=10001
  table_port=10002
  scheduler_endpoint=http://durable-task-scheduler:8080
else
  azurite_host=127.0.0.1
  blob_port="$("${compose[@]}" port azurite 10000 | sed 's/.*://')"
  queue_port="$("${compose[@]}" port azurite 10001 | sed 's/.*://')"
  table_port="$("${compose[@]}" port azurite 10002 | sed 's/.*://')"
  scheduler_port="$("${compose[@]}" port durable-task-scheduler 8080 | sed 's/.*://')"
  scheduler_endpoint="http://127.0.0.1:$scheduler_port"
fi

export AZURITE_BLOB_HOST="$azurite_host"
export AZURITE_BLOB_PORT="$blob_port"
export AZURITE_QUEUE_PORT="$queue_port"
export AZURITE_TABLE_PORT="$table_port"
storage_connection="$(python -c 'from scripts._azurite import AZURITE_CONN_STR; print(AZURITE_CONN_STR)')"
export AzureWebJobsStorage="$storage_connection"
export DURABLE_TASK_SCHEDULER_CONNECTION_STRING="Endpoint=$scheduler_endpoint;TaskHub=DurableFunctionsHub;Authentication=None"
"$@"
