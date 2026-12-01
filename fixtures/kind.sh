#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
CLUSTER=envoy-study
KUBECONFIG=$ROOT/.state/kind.kubeconfig
export KUBECONFIG

usage() {
    printf '%s\n' 'Usage: sh fixtures/kind.sh up CONFIG_DIR | kubectl ARG ... | down' >&2
    exit 2
}

case "${1:-}" in
    kubectl)
        shift
        exec kubectl -n "$CLUSTER" "$@"
        ;;
    down)
        [ "$#" -eq 1 ] || usage
        kind delete cluster --name "$CLUSTER"
        rm -f -- "$KUBECONFIG"
        exit 0
        ;;
    up) [ "$#" -eq 2 ] || usage ;;
    *) usage ;;
esac

configs=$(CDPATH= cd -- "$2" && pwd)
for name in envoy sidecar-a sidecar-b sidecar-c egress; do
    if [ ! -s "$configs/$name.yaml" ]; then
        printf 'Missing learner bootstrap: %s/%s.yaml\n' "$configs" "$name" >&2
        exit 1
    fi
done
sh "$ROOT/fixtures/pki.sh"
if ! kind get clusters | grep -Fxq "$CLUSTER"; then
    kind create cluster --name "$CLUSTER" --kubeconfig "$KUBECONFIG" \
        --image kindest/node:v1.34.11@sha256:44e222ee2132dab25ff87301682f89eb82c7880ea3a1bf543bfe9708fd08d67d --config - <<'YAML'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
networking:
  disableDefaultCNI: true
  podSubnet: 192.168.0.0/16
YAML
else
    kind export kubeconfig --name "$CLUSTER" --kubeconfig "$KUBECONFIG"
fi
# Calico is required: the default CNI is not used to demonstrate egress policy.
kubectl apply --server-side -f https://raw.githubusercontent.com/projectcalico/calico/v3.31.5/manifests/calico.yaml
kubectl -n kube-system rollout status daemonset/calico-node --timeout=300s
kubectl wait --for=condition=Ready nodes --all --timeout=180s

sh "$ROOT/lab.sh" compose build authz xds
kind load docker-image --name "$CLUSTER" envoy-study-policy:local envoy-study-xds:local
kubectl create namespace "$CLUSTER" --dry-run=client -o yaml | kubectl apply -f -
k() { kubectl -n "$CLUSTER" "$@"; }
k create configmap lab-config \
    --from-file="$configs/envoy.yaml" --from-file="$configs/sidecar-a.yaml" --from-file="$configs/sidecar-b.yaml" \
    --from-file="$configs/sidecar-c.yaml" --from-file="$configs/egress.yaml" \
    --dry-run=client -o yaml | k apply -f -
k create configmap lab-fixtures --from-file="$ROOT/http/http_service.py" --from-file="$ROOT/fixtures/httpctl.py" \
    --from-file="$ROOT/fixtures/tls_origin.py" --from-file="$ROOT/fixtures/otel.yaml" --dry-run=client -o yaml | k apply -f -
k create secret generic lab-certs --from-file="$ROOT/.state/certs" --dry-run=client -o yaml | k apply -f -
jq -n -f "$ROOT/fixtures/kind.jq" | k apply -f -
k rollout restart deployment/envoy deployment/sidecar-a deployment/sidecar-b deployment/sidecar-c deployment/egress
k get pods,svc
