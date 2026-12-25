#!/usr/bin/env bash
# Installs the chart on the current (throwaway) cluster from locally built images and uses it like a person would:
# wait until it is ready, upload a document, build a chatbot and search it. Usage: deploy/helm/smoke.sh IMAGE_TAG
set -euo pipefail
chart="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/archie"
key="smoke-test-key"

helm lint "$chart" --strict
if helm template x "$chart" --set ingress.enabled=true >/dev/null 2>&1; then
  echo "an ingress without a key must be refused" >&2
  exit 1
fi
if helm template x "$chart" --set persistence.accessMode=ReadWriteMany >/dev/null 2>&1; then
  echo "several nodes without PostgreSQL must be refused" >&2
  exit 1
fi
helm template x "$chart" --set ingress.enabled=true --set secrets.RAG_API_KEY=k --set qdrant.enabled=false \
  --set qdrant.url=http://q:6333 --set persistence.sourcesClaim=docs \
  --set persistence.accessMode=ReadWriteMany --set secrets.RAG_DATABASE_URL=postgresql://db/a --set worker.replicas=3 | kubectl apply --dry-run=server -f - >/dev/null

trap 'kubectl get pods,pvc -o wide; kubectl describe pods | tail -60; kubectl logs -l app.kubernetes.io/name=archie --all-containers --tail=60 || true' ERR
helm install archie "$chart" --set image.registry=docker.io/library --set image.tag="$1" --set secrets.RAG_API_KEY="$key" \
  --set persistence.state=1Gi --set persistence.models=2Gi --set qdrant.storage=1Gi --wait --timeout 6m

kubectl port-forward service/archie 8088:80 >/dev/null &
forward=$!
trap 'kill $forward' EXIT
api() { curl -fsS --retry 10 --retry-connrefused --retry-delay 1 -H "Authorization: Bearer $key" "$@"; }

api http://127.0.0.1:8088/api/system/ready | grep -q '"ready":true'
[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8088/api/kbs)" = 401 ] # locked without the key
config='{"name":"smoke","config":{"source":{"type":"uploads"},"embedding":{"provider":"fastembed","model":"BAAI/bge-small-en-v1.5"}}}'
kb=$(api -H 'content-type: application/json' -d "$config" http://127.0.0.1:8088/api/kbs | jq -r .id)
printf '# Keys\n\nThe spare key hangs behind the blue door in the hall.\n' >/tmp/keys.md
api -F "files=@/tmp/keys.md" "http://127.0.0.1:8088/api/kbs/$kb/uploads" >/dev/null
job=$(api -X POST "http://127.0.0.1:8088/api/kbs/$kb/builds" | jq -r .job_id)
for _ in $(seq 60); do
  status=$(api "http://127.0.0.1:8088/api/jobs/$job" | jq -r .status)
  [[ "$status" == queued || "$status" == running ]] || break
  sleep 5
done
[ "$status" = completed ] || { api "http://127.0.0.1:8088/api/jobs/$job"; false; }

# Search through MCP: no language model needed. The worker built it, the API reads it, Qdrant holds it.
call='{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"search","arguments":{"chatbot_name":"smoke","question":"Where is the spare key?"}}}'
api -H 'content-type: application/json' -H 'accept: application/json, text/event-stream' -d "$call" \
  http://127.0.0.1:8088/mcp | grep -q 'blue door'

# A restart must keep the chatbot.
kubectl rollout restart deployment/archie-api
kubectl rollout status deployment/archie-api --timeout 3m
api "http://127.0.0.1:8088/api/kbs/$kb" | grep -q '"name":"smoke"'
echo "the chart works"
