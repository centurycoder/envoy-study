# Capstone — Production-style service mesh

Assemble the proxies you configured in earlier labs, then repeat the rollout on kind. Keep your bootstraps and portable discovery resources in `configs/capstone/`; you do not need to write application code or use a service-mesh product.

## 1. Set up the lab

```sh
C=configs/capstone
mkdir -p "$C"
sh fixtures/pki.sh
sh lab.sh up stable canary authz jwks tls-a tls-b otel xds
sh lab.sh fault stable clear
sh lab.sh fault canary clear
curl -fsS http://127.0.0.1:18001/health
```

The fixture interfaces are the same as in the earlier labs:

| Fixture | Address or contract |
|---|---|
| `stable`, `canary`, `authz`, `jwks` | Compose service DNS with container port `8080`; use the [Lab 8 policy fixture](policy-and-grpc.md#lab-8--http-authorization-jwt-and-rate-limiting) for tokens and authorization decisions |
| App A/B/C | Start after their sidecars; each app listens on `127.0.0.1:8080` in its sidecar's namespace |
| `tls-a`, `tls-b` | Container port `8443`; use the partner SNI and CA from Lab 7 |
| `otel` | OTLP gRPC at `otel:4317`; `sh lab.sh compose logs otel` shows exported spans |
| `xds` | Envoy uses `xds:18000`; the host publisher is `http://127.0.0.1:18001` |

The Kubernetes repeat requires `kind` and `kubectl`. The helper creates a dedicated cluster and kubeconfig under `.state/`, installs pinned Calico for egress enforcement, and uses the same service names and ports. Deploy it only after authoring the bootstraps below.

## 2. Prepare your Envoy configuration

Write `envoy.yaml`, `sidecar-a.yaml`, `sidecar-b.yaml`, `sidecar-c.yaml`, `egress.yaml`, and `snapshot.json` under `configs/capstone/`. Reuse your own earlier work and meet these requirements:

| Proxy | Required behavior |
|---|---|
| Ingress | Terminate TLS for `public.lab.test` and `admin.lab.test` on `8443`. Serve public `/rollout` through stable and canary; require both an admin client certificate and an authorized JWT for `/admin`. Apply scoped rate limits and GET-only retries with an overall deadline. Send public `/workload` to A's inbound listener on `sidecar-a:15006`. |
| A and C | Use distinct workload identities to call B over mTLS. A also sends its partner traffic through the egress Envoy. A's inbound listener forwards to its loopback app; outbound listeners are available only inside the workload's namespace. The echo app does not automatically call another service: drive outbound tests from inside the workload. |
| B | Verify peer identity and authorize only A. Keep the application listener private. Limit simultaneous work; configure A to check B's health over mTLS and explain how a passive failure would affect host eligibility. Use the `app-b-workload` identity in `/certs/app-b-sds.yaml` and demonstrate rotation without restarting B. |
| Egress | Allow only the two known partners, originate verified TLS with correct SNI and SAN checks, reject CONNECT and unknown destinations, and log the requested destination and upstream evidence. |
| Ingress discovery | Use ADS as in [Lab 12](xds.md#move-the-same-graph-to-sotw-ads), with node ID `capstone-ingress`. Update routes and clusters dynamically and use EDS for stable/canary membership. Keep the connection to the control plane independent of the resources it serves. |

With separate stable and canary clusters, ejecting a canary host must not silently shift its route's weight to stable. Work out how to detect repeated local-origin failures such as timeouts on your canary cluster and how to prove ejection. For observability, correlate request IDs across proxy logs and export spans to `otel:4317` using the [OpenTelemetry tracer reference](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/trace/v3/opentelemetry.proto.html). Send a sampled `traceparent` through A→B using the [Lab 6 probe](networking.md#lab-6--explicit-sidecar-mesh). The spans should have the same trace ID and different span IDs.

#### Bring up your proxies and publish your initial snapshot

```sh
C=configs/capstone
sh lab.sh proxy sidecar-b "$C/sidecar-b.yaml"
sh lab.sh proxy sidecar-a "$C/sidecar-a.yaml"
sh lab.sh proxy sidecar-c "$C/sidecar-c.yaml"
sh lab.sh proxy egress "$C/egress.yaml"
sh lab.sh up app-a app-b app-c
```

Follow the [publisher contract](xds.md#publish-your-capstone-resources). Your initial `snapshot.json` should route all `/rollout` traffic to stable. Use `"@stable@"` and `"@canary@"` for the EDS socket addresses in the tracked JSON; the command below supplies only the current addresses. Policy, weights, resource graphs and update order are yours to design.

```sh
R=.state/xds/capstone-compose
mkdir -p "$R"
backend_ip() {
  sh lab.sh compose exec -T stable python -c \
    'import socket, sys; print(socket.gethostbyname(sys.argv[1]))' "$1"
}
stable_ip=$(backend_ip stable)
canary_ip=$(backend_ip canary)
P=http://127.0.0.1:18001
publish_capstone() {
  jq --arg stable "$stable_ip" --arg canary "$canary_ip" -f fixtures/xds/render-eds.jq "$1" > "$R/snapshot.next" &&
    mv "$R/snapshot.next" "$R/snapshot.json" &&
    curl -fsS -X PUT -H 'Content-Type: application/json' --data-binary "@$R/snapshot.json" "$P/snapshot/capstone-ingress"
}
publish_capstone "$C/snapshot.json"
sh lab.sh run "$C/envoy.yaml"
```

Before sampling traffic, find the relevant ACK and check active state. A successful publisher HTTP response does not imply acceptance. Omit `version` to let the fixture generate one, or use a distinct version per update.

```sh
public() {
  curl --noproxy '*' --cacert .state/certs/ingress-ca.pem \
    --resolve public.lab.test:8443:127.0.0.1 -sS --max-time 4 "$@" 'https://public.lab.test:8443/rollout'
}
public | jq -r .service
curl -fsS "$P/events" | jq '.[] | select(.node == "capstone-ingress")'
```

In another terminal, copy `public()` and run `while :; do public -w '\n%{http_code} %{time_total}\n'; sleep 0.25; done`. In the first terminal, author and publish route changes for 0%, 10%, 50%, and 100% canary. Wait for the corresponding RDS ACK before counting traffic at each stage. Keep the probe rate below the public quota so weighting and rate-limit rejections don't obscure each other. Save the source variants you want to compare in `configs/capstone/`; publish them with `publish_capstone PATH`.

#### Prove the policy boundaries and inject incidents

```sh
admin_jwt=$(sh lab.sh compose exec -T jwks python jwks.py token admin)
curl --noproxy '*' --cacert .state/certs/ingress-ca.pem \
  --cert .state/certs/ingress-client.pem --key .state/certs/ingress-client.key \
  --resolve admin.lab.test:8443:127.0.0.1 -sS -i \
  -H "Authorization: Bearer $admin_jwt" https://admin.lab.test:8443/admin
```

Omit the client certificate, then omit the JWT, then send a valid user JWT. Distinguish TLS handshake rejection, `401`, and `403`. Also repeat the Lab 6 authorized/unauthorized workload and Lab 7 proxied/direct egress checks; ingress success does not prove either boundary.

| Change while traffic is running | Evidence to collect |
|---|---|
| At 50% canary, run `sh lab.sh fault canary delay_ms=3000` | Compare latency, timeout flags, outlier counters and endpoint flags against stable. Health checks still answer. If the single canary is ejected, that cluster receives its configured weight but has no eligible host. |
| Roll back to 0% | After the ACK no new requests should go to canary. Show stable traffic recovering without resetting Envoy uptime. |
| `sh fixtures/pki.sh rotate-workload-b` | Compare the certificate serial in `sh lab.sh admin /certs sidecar-b` and verify fresh A→B connections still use the same verified URI identity. Check B's uptime and record any failed probes. |
| `sh lab.sh compose stop authz` | Public traffic still works; an otherwise valid `/admin` call fails closed. Test fail-open with a deliberate change, then restore fail-closed and `sh lab.sh up authz`. |
| `sh lab.sh compose stop xds` | Existing traffic still uses the last accepted config; a new publication cannot be made while the server is offline. Start it with `sh lab.sh up xds` and verify renewed subscriptions without restarting Envoy. |
| Remove the canary endpoint through EDS at 0% canary | Verify zero membership and uninterrupted stable traffic. Use `backend_ip canary` again before restoring a recreated container. |
| Send an invalid RDS resource | Confirm a NACK and that the last accepted route still serves stable. Republish good state. |

Clear both backend faults. Write an incident report in `configs/capstone/` with the status/cause, ACK/NACK, counter deltas, and paths that continued or failed open/closed. Distinguish route rollback, host ejection, and endpoint removal.

#### Repeat on kind

```sh
sh lab.sh down
sh fixtures/kind.sh up configs/capstone
k() { sh fixtures/kind.sh kubectl "$@"; }
k get pods,svc,networkpolicy
k rollout status deployment/xds --timeout=120s
```

In separate terminals run `sh fixtures/kind.sh kubectl port-forward svc/xds 18001:18001` and `sh fixtures/kind.sh kubectl port-forward deployment/envoy 8443:8443 9901:9901`. Both bind host loopback by default. `lab.sh admin` is Compose-only; use `curl -fsS http://127.0.0.1:9901/config_dump` here.

In the shell with `publish_capstone` defined, point it at the kind-specific runtime directory and current Pod IPs; the tracked snapshot and publisher URL do not change:

```sh
R=.state/xds/capstone-kind
mkdir -p "$R"
k rollout status deployment/stable --timeout=120s
k rollout status deployment/canary --timeout=120s
stable_ip=$(k get pods -l app=stable -o jsonpath='{.items[0].status.podIP}')
canary_ip=$(k get pods -l app=canary -o jsonpath='{.items[0].status.podIP}')
publish_capstone configs/capstone/snapshot.json
```

Verify the ACK and repeat the rollout. Republish when a Pod IP changes; the toy control plane does not watch Kubernetes. Mint fresh JWTs with `k exec deploy/jwks -- python jwks.py token admin`, and inject faults with `k exec deploy/canary -c app -- python /fixtures/httpctl.py delay_ms=3000`. To repeat an outage, scale `deployment/authz` or `deployment/xds` to zero, then back to one replica. Restart the xDS port-forward after recovering its Pod.

For the network probes, replace `sh lab.sh compose exec -T app-a python -` with `k exec -i deploy/sidecar-a -c app -- python -`. Probe `k get svc tls-a -o jsonpath='{.spec.clusterIP}'` on port `8443` directly from App A: this must fail while the proxied partner request succeeds. Inspect `k logs deploy/sidecar-b -c envoy` for the workload authorization result.

To repeat workload rotation:

```sh
sh fixtures/pki.sh rotate-workload-b
k create secret generic lab-certs --from-file=.state/certs --dry-run=client -o yaml | k apply -f -
```

Mounted Secrets update asynchronously. Repeat a fresh A→B connection until the serial changes; use B's admin interface via a separate loopback port-forward when reading `/certs`. `kind.sh up` restarts proxy Deployments for bootstrap edits; use xDS publication for live configuration changes. Stop the port-forwards, then `sh fixtures/kind.sh down` to remove only this named cluster.
