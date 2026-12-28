#!/usr/bin/env bash
# Builds the images and starts OmniQA in a new kind cluster. For CI.
set -euo pipefail
cd "$(dirname "$0")/../../.."
secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(48))'; }

docker build -q -f infrastructure/docker/control-plane.Dockerfile -t omniqa/control-plane:0.1.0 .
docker build -q -f infrastructure/docker/web-worker.Dockerfile -t omniqa/web-worker:0.1.0 .
docker build -q -f infrastructure/docker/dashboard.Dockerfile -t omniqa/dashboard:0.1.0 .
kind create cluster --wait 120s \
  --image kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed
for image in control-plane web-worker dashboard; do kind load docker-image "omniqa/$image:0.1.0"; done

owner=$(secret) app=$(secret) system=$(secret) worker=$(secret)
for namespace in data omniqa omniqa-workers; do kubectl create namespace "$namespace"; done
kubectl -n data create configmap init-db --from-file=infrastructure/docker/init-db.sh
kubectl -n data create secret generic postgres --from-literal=POSTGRES_PASSWORD="$owner" \
  --from-literal=OMNIQA_APP_DB_PASSWORD="$app" --from-literal=OMNIQA_SYSTEM_DB_PASSWORD="$system"
database() { echo "postgresql+psycopg://$1:$2@postgres.data/omniqa"; }
kubectl -n omniqa create secret generic omniqa-migrate --from-literal=OMNIQA_DATABASE_URL_OWNER="$(database postgres "$owner")"
kubectl -n omniqa create secret generic omniqa-control \
  --from-literal=OMNIQA_DATABASE_URL_APP="$(database omniqa_app "$app")" \
  --from-literal=OMNIQA_DATABASE_URL_SYSTEM="$(database omniqa_system "$system")" \
  --from-literal=OMNIQA_REDIS_URL=redis://redis.data:6379/0 --from-literal=OMNIQA_MASTER_KEY="$(secret)" \
  --from-literal=OMNIQA_TOKEN_SIGNING_KEY="$(secret)" --from-literal=OMNIQA_CLOUD_WORKER_KEY="$worker"
kubectl -n omniqa-workers create secret generic omniqa-worker --from-literal=OMNIQA_WORKER_TOKEN="$worker"

kubectl apply -k infrastructure/ci/kind
kubectl -n data rollout status deployment/postgres deployment/redis --timeout=180s
kubectl -n omniqa wait --for=condition=complete job/omniqa-migrate --timeout=240s
for deployment in api control-worker dashboard; do kubectl -n omniqa rollout status "deployment/$deployment" --timeout=300s; done
kubectl -n omniqa-workers rollout status deployment/web-worker --timeout=300s
