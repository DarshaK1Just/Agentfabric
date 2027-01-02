#!/usr/bin/env bash
# Runs the whole system on a local Kubernetes cluster (needs Docker and kind) and tries to make it pay twice.
#   demo.sh up      build and start everything, with a little traffic for the dashboard: http://127.0.0.1:3300
#   demo.sh load    ask for debts at a steady pace, then check every answer against the provider's ledger
#   demo.sh chaos   the same, while killing workers, a Kafka broker, an API copy, Redis and both databases
#   demo.sh down    delete the cluster
# KEYS=honoured (default), ignored: the provider pays again for a repeated key, or lied: it ignores keys but the workers were told
# it honours them. "lied" must fail; it shows that the check can.
# TRACE is the share of requests traced, 0 to 1 (default 0.01). Traces: http://127.0.0.1:16686
set -euo pipefail
cd "$(dirname "$0")"
export KUBECONFIG=$PWD/.kubeconfig       # leaves your own kubectl settings alone
RATE=${RATE:-5000} BATCH=${BATCH:-1} REPEATS=${REPEATS:-0.2} FOR=${FOR:-30s} KEYS=${KEYS:-honoured} TRACE=${TRACE:-0.01} CPUS=${CPUS:-10} MEMORY=${MEMORY:-14g}
KEDA=https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2.yaml
k() { docker exec -i settled-control-plane kubectl "$@"; }

up() {
  docker build -q -t settled:dev ..
  kind get clusters 2>/dev/null | grep -qx settled || kind create cluster --config kind.yaml --image kindest/node:v1.36.1 --wait 90s
  docker update --cpus "$CPUS" --memory "$MEMORY" --memory-swap "$MEMORY" settled-control-plane >/dev/null
  for image in settled:dev apache/kafka:4.1.1 postgres:16-alpine redis:8.10.0 \
    prom/prometheus:v3.17.0 grafana/grafana:13.4.1 jaegertracing/jaeger:2.19.0; do
    # Copying an image in is heavy on the disk: do it once. Ours is copied every time, as it may have been rebuilt.
    [ "$image" = settled:dev ] || ! docker exec settled-control-plane crictl inspecti -q "$image" >/dev/null 2>&1 || continue
    docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image"
    docker save "$image" | docker exec -i settled-control-plane ctr -n k8s.io images import - >/dev/null
  done
  quiet 2>/dev/null || true   # traffic from an earlier up
  k apply --server-side -f "$KEDA" >/dev/null
  k apply -f - < data.yaml
  if ! k -n settled get secret settled >/dev/null 2>&1; then
    local password token
    password=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n') token=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
    k apply -f - >/dev/null <<EOF
{"apiVersion":"v1","kind":"Secret","metadata":{"name":"settled","namespace":"settled"},"stringData":{"db-password":"$password","token":"$token",
"database-url":"postgres://postgres:$password@postgres-0.postgres.settled.svc.cluster.local:5432/settled postgres://postgres:$password@postgres-1.postgres.settled.svc.cluster.local:5432/settled"}}
EOF
  fi
  k -n settled rollout status statefulset/postgres statefulset/kafka --timeout=180s
  k -n settled delete job migrate --ignore-not-found >/dev/null
  k apply -f - < migrate.yaml
  k -n settled wait --for=condition=complete job/migrate --timeout=120s
  k apply -f - < demo-provider.yaml
  k -n settled create configmap dashboard --from-file=settled.json=/dev/stdin --dry-run=client -o yaml < dashboard.json | k apply -f -
  k apply -f - < observe.yaml
  k -n keda rollout status deployment --timeout=180s
  local rebuilt; rebuilt=$(k -n settled get deployment api -o name 2>/dev/null || true)
  until app; do sleep 3; done      # KEDA's own checks can take a moment to start
  # Pick up a rebuilt image. On a new cluster this would only start everything twice, which a small machine has no room for.
  [ -z "$rebuilt" ] || k -n settled rollout restart deployment api worker provider >/dev/null
  k -n settled rollout status deployment --timeout=180s
  quiet
  run trickle -rate=50 -repeats=0.2 -for=30m -drain=30s >/dev/null
  echo "Dashboard: http://127.0.0.1:3300   (50 requests a second for the next 30 minutes; load and chaos stop them)"
}

app() { # app [sed expression]: the services, tracing the share asked for
  sed -e "s/value: \"0.01\"/value: \"$TRACE\"/" -e "${1:-}" app.yaml | k apply -f -
}

quiet() { k -n settled delete job trickle --ignore-not-found >/dev/null; }

run() { # run NAME ARGS...: a job that asks for debts
  local name=$1; shift
  k apply -f - <<EOF
apiVersion: batch/v1
kind: Job
metadata: {name: $name, namespace: settled}
spec:
  backoffLimit: 0
  template:
    metadata: {labels: {app: load}}
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: load
          image: settled:dev
          args: [load, "-api=http://api:8080", "-provider=http://provider:8080"$(printf ', "%s"' "$@")]
          env: [{name: SETTLED_TOKEN, valueFrom: {secretKeyRef: {name: settled, key: token}}}]
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
EOF
}

keys() {
  local provider=true worker=true
  case $KEYS in honoured) ;; ignored) provider=false worker=false ;; lied) provider=false ;; *) echo "unknown KEYS=$KEYS"; exit 2 ;; esac
  sed "s/fake-provider,/fake-provider, -honours-keys=$provider,/" demo-provider.yaml | k apply -f - >/dev/null
  app "s/-provider-honours-keys\]/-provider-honours-keys=$worker]/" >/dev/null
  k -n settled rollout status deployment --timeout=120s >/dev/null
  k -n settled wait --for=jsonpath='{.status.terminatingReplicas}'=0 deployment --all --timeout=90s >/dev/null
}

load() {
  quiet
  keys
  k -n settled delete job load --ignore-not-found >/dev/null
  run load -rate="$RATE" -batch="$BATCH" -repeats="$REPEATS" -for="$FOR" -drain=150s -tries=8
  local start=$SECONDS
  while [ -z "$(k -n settled get job load -o jsonpath='{.status.succeeded}{.status.failed}')" ]; do
    echo "$((SECONDS - start))s  workers: $(k -n settled get deployment worker -o jsonpath='{.status.readyReplicas}')"
    [ "${1:-}" = chaos ] && strike $((SECONDS - start))
    sleep 4
  done
  k -n settled logs job/load
  [ "$(k -n settled get job load -o jsonpath='{.status.succeeded}')" = 1 ]
}

kill_pod() { echo "      killing $1"; k -n settled delete pod "$1" --grace-period=0 --force --wait=false >/dev/null 2>&1 || true; }
one_of() { k -n settled get pods -l app="$1" --field-selector=status.phase=Running -o name | shuf -n1 | cut -d/ -f2; }
struck=""
strike() { # a worker every round for the first 40 seconds, and each of the others once
  [ "$1" -lt 40 ] && kill_pod "$(one_of worker)"
  for hit in 8:kafka-1 12:redis 16:api 24:postgres-0 32:postgres-1; do
    [ "$1" -ge "${hit%%:*}" ] && [[ $struck != *$hit* ]] || continue
    struck+=" $hit"
    case $hit in *api|*redis) kill_pod "$(one_of "${hit#*:}")" ;; *) kill_pod "${hit#*:}" ;; esac
  done
}

case "${1:-}" in
  up) up ;; load) load ;; chaos) load chaos ;; down) kind delete cluster --name settled; rm -f .kubeconfig ;;
  *) sed -n '2,9p' "$0"; exit 2 ;;
esac
