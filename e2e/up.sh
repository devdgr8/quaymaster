#!/usr/bin/env bash
# Creates a kind cluster with the shop and Quaymaster in it. Safe to run again after a change.
#
#   bash e2e/up.sh                       # needs docker, kind, kubectl, helm and uv
#   uv run --all-extras e2e/drill.py     # break things and watch
#   kind delete cluster --name quay
set -euo pipefail
cd "$(dirname "$0")/.."

kind get clusters 2>/dev/null | grep -qx quay || kind create cluster --name quay --wait 120s
kubectl config use-context kind-quay >/dev/null

# Without attestations, because `kind load` cannot import them.
docker build --quiet --provenance=false -t quaymaster-shop:dev deploy/shop &
docker build --quiet --provenance=false -t quaymaster:dev . &
wait
kind load docker-image --name quay quaymaster-shop:dev quaymaster:dev

helm upgrade --install shop deploy/helm/shop --namespace shop --create-namespace

# One token per role, new on every cluster. Only their hashes go into it.
if ! kubectl -n quaymaster get secret quaymaster >/dev/null 2>&1; then
  umask 077
  rm -rf e2e/.state && mkdir e2e/.state
  for role in operator agent viewer; do
    uv run --quiet quaymaster token "$role-1" "$role" --file e2e/.state/tokens.yaml >"e2e/.state/$role" 2>/dev/null
  done
  kubectl create namespace quaymaster --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kubectl -n quaymaster create secret generic quaymaster --from-file=e2e/.state/tokens.yaml
fi

helm upgrade --install quaymaster deploy/helm/quaymaster --namespace quaymaster -f e2e/values.yaml
kubectl -n quaymaster rollout restart statefulset/quaymaster >/dev/null
kubectl -n shop rollout status deploy --timeout=180s
kubectl -n quaymaster rollout status statefulset/quaymaster --timeout=180s
