#!/usr/bin/env bash
# The network policies, seen from pods: metrics only from a labelled namespace, and no way from a worker to the database.
set -euo pipefail
image=redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe
address=$(kubectl -n omniqa get pod -l app=api -o jsonpath='{.items[0].status.podIP}')
kubectl create namespace monitoring
kubectl label namespace monitoring omniqa/monitoring=true
read_metrics() {
  kubectl -n "$1" run "probe-$RANDOM" --rm -i --quiet --restart=Never --image="$image" --command -- \
    sh -c "wget -q -T 5 -O- http://$address:9464/metrics | grep -c omniqa_http_seconds"
}
read_metrics monitoring
if read_metrics default; then echo "The default namespace can read metrics"; exit 1; fi

connect='import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 5)'
worker() { kubectl -n omniqa-workers exec deployment/web-worker -- python -c "$connect" "$@" 2>/dev/null; }
worker api.omniqa 8400
if worker postgres.data 5432; then echo "A worker can reach the database"; exit 1; fi
echo "The policies hold"
