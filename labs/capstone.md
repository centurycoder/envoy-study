# Capstone — Production-style service mesh

Assemble the configurations you wrote, then move them to Kubernetes unchanged except for endpoint addresses and the mechanism that delivers files. Use the supplied apps, TLS origins, authorizer, JWKS, collector, and ADS server. No service mesh product or new application code is needed.

## 1. Assemble Compose

Save your five bootstraps in `.state/capstone/` as `envoy.yaml`, `sidecar-a.yaml`, `sidecar-b.yaml`, `sidecar-c.yaml`, and `egress.yaml`. Keep both sidecar A outbound listeners from [Lab 7](networking.md#lab-7--egress-gateway-and-tls-origination) and the inbound TLS/RBAC on B from [Lab 6](networking.md#lab-6--explicit-sidecar-mesh). Add an A inbound `15006` listener forwarding to its local app on `127.0.0.1:8080`; route `/workload` from ingress to `sidecar-a:15006`. Keep A's inbound separate from the loopback-only outbound listeners. The inbound `/workload` call and the calls A makes from inside its namespace are distinct requests, not an automatic fan-out by the fixture.

| Proxy | Reuse and combine |
|---|---|
| `envoy` | Lab 5 TLS filter chains on `8443` for `public.lab.test` and `admin.lab.test`; public `/rollout` to stable/canary, admin `/admin` to stable via Lab 8 JWT and ext_authz; local rate limits and GET-only timeout/retry policies. On public routes disable ext_authz per route; on `/admin` require the admin client certificate **and** admin JWT. |
| `sidecar-a`, `sidecar-c` | Lab 6 mTLS outbound to B using distinct workload identities; A also has the Lab 7 outbound path to egress. |
| `sidecar-b` | Lab 6 authenticated principal and HTTP RBAC; only A reaches B's loopback app. Use a short local upstream pool limit; on A, health-probe B over mTLS and add passive outlier detection for a real multi-endpoint B pool. |
| `egress` | Lab 7 exact allowlist with TLS origination, SNI and SAN checks; deny all other destinations and CONNECT; log authority, transport failure, and bytes. |
| `xds` | [Lab 12 ADS](xds.md#2-move-the-same-graph-to-sotw-ads): `node.id: capstone-ingress`, static management cluster, dynamic RDS/CDS and EDS for stable/canary. Keep listeners static if you want to debug TLS separately. |

For live workload rotation, replace B's static `common_tls_context.tls_certificates` with `tls_certificate_sds_secret_configs` using name `app-b-workload` and `sds_config.path_config_source` with `path: /certs/app-b-sds.yaml` and `poll_interval: 2s`. Retain `%UPSTREAM_PEER_URI_SAN%` in A's logs. For this exercise, set `common_http_protocol_options.max_requests_per_connection: 1` on A's B cluster so the probe opens a fresh TLS connection for each request.

Start the non-proxy dependencies, then the proxies with your own configurations:

```sh
C=.state/capstone
mkdir -p "$C"
sh fixtures/pki.sh
sh lab.sh up stable canary authz jwks tls-a tls-b otel xds
sh lab.sh proxy sidecar-b "$C/sidecar-b.yaml"
sh lab.sh proxy sidecar-a "$C/sidecar-a.yaml"
sh lab.sh proxy sidecar-c "$C/sidecar-c.yaml"
sh lab.sh proxy egress "$C/egress.yaml"
sh lab.sh up app-a app-b app-c
```

Configure active health on stable/canary as in Lab 4. With only one host in each weighted cluster, an unhealthy canary **does not** move its route's weight to stable. Demonstrate that separately from a shared multi-host cluster that ejects individual hosts. To observe timeout-driven ejection in the single-host canary cluster, explicitly allow one ejection (`max_ejection_percent: 100`), use `split_external_local_origin_errors: true`, `consecutive_local_origin_failure: 2` and `enforcing_consecutive_local_origin_failure: 100`, and disable panic and health-check unejection for this experiment. Keep these settings local to the lab.

For traces, use Lab 11's JSON log fields on each hop, with a different service label. Add a `STRICT_DNS` cluster `otel` for `otel:4317` with explicit HTTP/2 upstream options, and to each request-processing HCM add:

```yaml
tracing:
  provider:
    name: envoy.tracers.opentelemetry
    typed_config:
      "@type": type.googleapis.com/envoy.config.trace.v3.OpenTelemetryConfig
      grpc_service:
        envoy_grpc: {cluster_name: otel}
      service_name: ingress # choose a different name for each proxy
```

Send a unique `x-request-id` and sampled W3C `traceparent` through A→B; use [the Lab 6 probe](networking.md#lab-6--explicit-sidecar-mesh). Match the request ID across sidecar logs and the trace ID across the collector's `sh lab.sh compose logs otel` output. Trace span IDs should differ. This backend logs spans for study; it is not a trace store.

## 2. Publish and shift traffic

Follow the [publisher contract](xds.md#publish-your-capstone-resources). Build a snapshot JSON `$C/initial.json` with `cds`, `rds`, and `eds` from your bootstrap. Name the application clusters `stable_pool` and `canary_pool`. The `/rollout` route must have `name: rollout`. Use literal container IPs in its EDS assignments:

```sh
for backend in stable canary; do
  sh lab.sh compose exec -T stable python -c \
    'import socket, sys; print(sys.argv[1], socket.gethostbyname(sys.argv[1]))' "$backend"
done
```

Keep the control-plane cluster static. The initial snapshot may contain other CDS clusters such as `authz`, `jwks`, and `otel` if they aren't in that bootstrap; don't define the same cluster both ways. Initially send `rollout` 100% to stable. Define these commands in the same shell and publish before running ingress so its dependent resources can warm:

```sh
C=.state/capstone
pub=http://127.0.0.1:18001/snapshot/capstone-ingress
publish() {
  curl -fsS -X PUT -H 'Content-Type: application/json' --data-binary "@$1" "$pub"
}
rollout() {
  percent=$1
  jq --argjson p "$percent" --arg v "rollout-$(date +%s)-$percent" '{version: $v, rds: .rds} |
    (.rds[].virtual_hosts[].routes[] | select(.name == "rollout") | .route) |=
    (del(.cluster) | .weighted_clusters = {clusters: ([
      {name: "stable_pool", weight: (100 - $p)}, {name: "canary_pool", weight: $p}
    ] | map(select(.weight > 0)))})' "$C/initial.json" > "$C/rollout.json"
  publish "$C/rollout.json"
}
public() {
  curl --noproxy '*' --cacert .state/certs/ingress-ca.pem \
    --resolve public.lab.test:8443:127.0.0.1 -sS --max-time 4 "$@" 'https://public.lab.test:8443/rollout'
}
publish "$C/initial.json"
sh lab.sh run "$C/envoy.yaml"
public | jq -r .service    # stable
```

In another terminal, copy the `public()` function, then run `while :; do public -w '\n%{http_code} %{time_total}\n'; sleep 0.25; done`. In the first terminal run `rollout 0`, `rollout 10`, `rollout 50`, and `rollout 100` **one at a time**. For each stage wait for the corresponding RDS ACK on `curl -fsS http://127.0.0.1:18001/events | jq` before counting replies. Saturating a rate limit skews observed weighting, so give the public loop a quota above this probe's rate.

Confirm the admin policy separately:

```sh
admin_jwt=$(sh lab.sh compose exec -T jwks python jwks.py token admin)
curl --noproxy '*' --cacert .state/certs/ingress-ca.pem \
  --cert .state/certs/ingress-client.pem --key .state/certs/ingress-client.key \
  --resolve admin.lab.test:8443:127.0.0.1 -sS -i \
  -H "Authorization: Bearer $admin_jwt" https://admin.lab.test:8443/admin
```

Omit the client certificate, then omit the JWT, then send a valid user JWT. Distinguish TLS handshake rejection, `401`, and `403`. Also repeat the Lab 6 authorized/unauthorized workload and Lab 7 proxied/direct egress checks; verifying ingress alone does not prove either boundary.

## 3. Inject the incidents

| Change while traffic is running | Check before moving on |
|---|---|
| `rollout 50`, then `sh lab.sh fault canary delay_ms=3000` | Compare the response latency, timeout flags, outlier counters and endpoint flags against stable. Health checks still answer. If the single canary is ejected, its route remains weighted but that cluster has no eligible host. |
| `rollout 0` | After the ACK no new requests should go to canary. Envoy uptime is unchanged and the stable path recovers without rebuilding containers. |
| `sh fixtures/pki.sh rotate-workload-b` | Keep A→B probes running. Compare the leaf serial in `sh lab.sh admin /certs sidecar-b` before and after the change. Verify A still logs the same upstream URI identity, B's Envoy uptime is unchanged and requests continue. To rotate the public leaf instead, use `rotate-public` and Lab 5's serial probe. |
| `sh lab.sh compose stop authz` | Public traffic still works; an otherwise valid `/admin` call fails closed (Lab 8 uses `503`). Test fail-open separately using a deliberate change to the filter; restore fail-closed and `sh lab.sh up authz`. |
| `sh lab.sh compose stop xds` | Existing traffic still uses the last accepted config; a new publication cannot be made while the server is offline. Start it with `sh lab.sh up xds` and verify renewed subscriptions. Do not restart a proxy to test stale state. |
| Remove canary from EDS | With traffic at 0% canary, replace just its assignment's `endpoints` with `[]` and publish the full EDS group. Verify zero membership and unchanged Envoy uptime. Stop canary only after that change; when restoring, resolve its address again. |
| Publish an invalid RDS resource | As in Lab 12, publish a route configuration with an empty `domains` array. Confirm the NACK and that the accepted 0% canary route still serves stable. Republish good state with a fresh version. |

Clear faults on both backends. Write an incident report containing the observed status/cause, ACK/NACK, counter deltas, and which paths continued or failed open/closed. Distinguish the effects of route rollback, host ejection, and endpoint removal.

## 4. Run the same configs on kind

Use Docker with `kind` and `kubectl` installed. The helper creates a dedicated `envoy-study` cluster and kubeconfig under `.state/`, installs pinned Calico to enforce network policy, and installs the fixture Pods and Services. The five Envoy bootstraps remain yours. `sidecar-a/b/c` each run Envoy and the app in one Pod; app ports still bind only to `127.0.0.1`. The caller Pods' egress policy allows DNS, B, egress, xDS, and the collector, but not the TLS origins directly. The images and CNI download on first use.

Stop Compose to free ports, then start the cluster:

```sh
sh lab.sh down
sh fixtures/kind.sh up .state/capstone
k() { sh fixtures/kind.sh kubectl "$@"; }
k get pods,svc,networkpolicy
k rollout status deployment/xds --timeout=120s
```

In two terminals run `sh fixtures/kind.sh kubectl port-forward svc/xds 18001:18001` and `sh fixtures/kind.sh kubectl port-forward deployment/envoy 8443:8443 9901:9901`. Both bind host loopback by default. `sh lab.sh admin` is Compose-only; here use `curl -fsS http://127.0.0.1:9901/config_dump`. The Compose DNS names are Service names in kind with the same ports. Use Pod IPs instead of Compose IPs for your EDS resources; republish if a Pod IP changes because this server does not watch Kubernetes.

```sh
C=.state/capstone-kind
mkdir -p "$C"
k rollout status deployment/stable --timeout=120s
k rollout status deployment/canary --timeout=120s
stable_ip=$(k get pods -l app=stable -o jsonpath='{.items[0].status.podIP}')
canary_ip=$(k get pods -l app=canary -o jsonpath='{.items[0].status.podIP}')
jq --arg stable "$stable_ip" --arg canary "$canary_ip" '
  .version="capstone-kind-initial" |
  (.eds[] | select(.cluster_name == "stable_pool").endpoints[].lb_endpoints[].endpoint.address.socket_address.address) = $stable |
  (.eds[] | select(.cluster_name == "canary_pool").endpoints[].lb_endpoints[].endpoint.address.socket_address.address) = $canary
' .state/capstone/initial.json > "$C/initial.json"
publish "$C/initial.json"   # reuse the shell function and publisher URL from step 2
```

Inspect ACKs before sending TLS traffic; ingress may be warming until the snapshot arrives. Reuse `rollout` with `C` set to the kind-specific directory. Mint a new admin JWT with `k exec deploy/jwks -- python jwks.py token admin` because this JWKS instance has a new signing key.

Repeat the rollout and at least one incident at each boundary. Use `k exec deploy/canary -c app -- python /fixtures/httpctl.py delay_ms=3000`, `k logs deploy/sidecar-b -c envoy`, `k scale deployment/authz --replicas=0`, and `k scale deployment/xds --replicas=0`; restore services to one replica and wait for rollout. A port-forward to xDS may exit when its Pod is removed: restart the port-forward after recovery. Use `k exec -i deploy/sidecar-a -c app -- python -` in place of `compose exec -T app-a python -` for the network probes. For the direct-origin negative test, use `k get svc tls-a -o jsonpath='{.spec.clusterIP}'` and probe that address on `8443` from App A; its proxied request should still work.

To update certificates in kind, rotate with the same helper and apply the new `lab-certs` Secret without rolling the Pods:

```sh
sh fixtures/pki.sh rotate-workload-b
k create secret generic lab-certs --from-file=.state/certs --dry-run=client -o yaml | k apply -f -
```

Mounted Secrets update asynchronously. Repeat a fresh A→B connection until the serial changes; do not conclude the SDS update succeeded merely because `kubectl apply` did. Verify B's `path_config_source.poll_interval` and that the Secret contains the newly referenced key and certificate. The kind helper's `up` command restarts the proxy Deployments for bootstrap edits; use xDS publication to change dynamic state without restarts. Stop the port-forwards, then `sh fixtures/kind.sh down` to remove only this named cluster.
