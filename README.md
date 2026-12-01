# Envoy Study Labs for a Cloud Traffic Engineer

The fixtures are supplied; **you write the Envoy configuration**. Start with one proxy and two HTTP backends. Add protocols, policy, and a control plane as you need them. All exercises use Envoy's v3 API and the pinned image `envoyproxy/envoy:v1.40.2`.

```mermaid
flowchart LR
    Client --> Ingress
    Ingress --> A[App A sidecar]
    A --> B[App B sidecar]
    A --> Egress --> Partners[Local TLS origins]
    XDS[xDS server] -. config .-> Ingress
```

| Lab | What you configure |
|---|---|
| [1. Static reverse proxy](#lab-1--static-reverse-proxy) | Listeners, HCM, routes, clusters, discovery |
| [2. Virtual hosts and HTTP routing](#lab-2--virtual-hosts-and-http-routing) | Route precedence, rewrites, headers, weighted routing |
| [3. Timeouts, retries, and failure budgets](#lab-3--timeouts-retries-and-failure-budgets) | Route and per-try deadlines, safe retries |
| [4. Health checks, outlier detection, and circuit breaking](#lab-4--health-checks-outlier-detection-and-circuit-breaking) | Host eligibility and overload protection |
| [5. TLS ingress and downstream mTLS](labs/networking.md#lab-5--tls-ingress-and-downstream-mtls) | SNI, certificate policy, rotation with SDS |
| [6. Explicit sidecar mesh](labs/networking.md#lab-6--explicit-sidecar-mesh) | Inbound/outbound listeners, peer identity, RBAC |
| [7. Egress gateway and TLS origination](labs/networking.md#lab-7--egress-gateway-and-tls-origination) | Allowlisted destinations and upstream TLS |
| [8. HTTP authorization, JWT, and rate limiting](labs/policy-and-grpc.md#lab-8--http-authorization-jwt-and-rate-limiting) | JWT, ext_authz, filter order and rate limits |
| [9. gRPC and HTTP/2](labs/policy-and-grpc.md#lab-9--grpc-and-http2) | gRPC routes, timeouts, streaming, health checks |
| [10. L4 TCP proxy and TLS passthrough](labs/networking.md#lab-10--l4-tcp-proxy-and-tls-passthrough) | TCP proxying, SNI inspection, idle timeout |
| [11. Observability and incident diagnosis](#lab-11--observability-and-incident-diagnosis) | Logs, stats, and root-cause evidence |
| [12. xDS dynamic configuration](labs/xds.md) | Filesystem discovery, ADS, resource updates, ACK/NACK |
| [Capstone](labs/capstone.md) | Assemble the topology in Compose, then run it on kind |

## Start here

**Use Docker Engine with the `docker compose` plugin, not the `podman-docker` wrapper.** If `docker` prints `Emulate Docker CLI using podman`, you are using Podman. On Ubuntu 26.04, rootless Podman can also hit a [network cleanup bug](https://bugs.launchpad.net/bugs/2154379) when Compose recreates containers. Use Docker Engine to keep the labs focused on Envoy.

### Ubuntu 26.04 VM

If switching from Podman, stop the old lab containers so they release host ports `18081` and `18082`. If Podman's network cleanup fails and the ports stay occupied, reboot the lab VM after saving your work. Remove only the `podman-docker` shim if installed; you can keep Podman and its data:

```sh
sudo apt remove podman-docker
```

Install Ubuntu's Docker Engine and Compose packages:

```sh
sudo apt update
sudo apt install docker.io docker-compose-v2 curl jq
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

Log out and back in for the group change. The [`docker` group grants root-equivalent access](https://docs.docker.com/engine/install/linux-postinstall/); only add users you trust with admin access to the VM. If you previously pointed the CLI at Podman, run `unset DOCKER_HOST DOCKER_CONTEXT` in your shell. Docker will pull its own images; switching engines does not remove your repository or `.state/` files.

### macOS

Install and start [Docker Desktop](https://docs.docker.com/desktop/setup/install/mac-install/), which includes Compose. Resume it if paused. Install `curl` and `jq` if they are missing.

### Start the fixtures

From the repository root, confirm `docker version` shows a reachable Docker Engine server and `docker compose version` succeeds. Later labs call out any additional tools.

```sh
docker version
docker compose version
sh lab.sh up
curl -fsS http://127.0.0.1:18081/echo/hello | jq
curl -fsS http://127.0.0.1:18082/echo/hello | jq
mkdir -p .state/work
```

These curls bypass Envoy and should return `service: stable` and `service: canary`. Both containers listen on port `8080`; use **`stable:8080` and `canary:8080` in Envoy**, not host ports `18081` and `18082`. The Compose lab does not use the older host-only `setup.sh` scripts or require a host Python installation.

| Command | Use it to |
|---|---|
| `sh lab.sh up [SERVICE ...]` | Start the default HTTP pair or selected fixtures without starting Envoy |
| `sh lab.sh check FILE` | Run `envoy --mode validate` on your YAML using the pinned image |
| `sh lab.sh run FILE` | Validate, then install and restart only the main Envoy; wait for its admin `/ready` |
| `sh lab.sh proxy SERVICE FILE` | Validate and start/restart a sidecar or the egress Envoy; reattach a running colocated app |
| `sh lab.sh admin /config_dump` | Inspect admin state; add an optional service name to select another Envoy |
| `sh lab.sh compose logs --tail=20 envoy stable` | Compare proxy and backend logs |
| `sh lab.sh down` | Remove the lab containers and networks; your `.state/` files remain |

Put your drafts anywhere; `.state/work/` is ignored. Every bootstrap needs this admin block. Envoy's traffic listeners can use `0.0.0.0` inside the container; Compose publishes ports `8080`, `8443` and `10000` only on host loopback. The admin port is **not published**; `lab.sh admin` reads it from the proxy's own network namespace.

```yaml
admin:
  address:
    socket_address: {address: 127.0.0.1, port_value: 9901}
```

```sh
sh lab.sh admin /server_info | jq '{version, state, uptime_current_epoch}'
sh lab.sh admin '/config_dump?include_eds' | jq -r '.configs[]."@type"'
sh lab.sh admin '/clusters?format=json' | jq '.cluster_statuses[] | {name, host_statuses}'
sh lab.sh admin '/stats?filter=^(http|cluster|listener)\.'
```

If startup fails, check `sh lab.sh compose ps -a` and `sh lab.sh compose logs envoy`. Validation checks schema and extensions; it does not prove DNS, upstream reachability, certificate trust, or routing behavior. If a port is already in use, stop the conflicting local service. These are local-only fixtures, not production services.

The readiness probe checks the loopback fault controller, not the application `/health` endpoint. An intentional `/health` failure in Lab 4 does not make Compose mark the fixture unready.

### Backend fault controls

Change a running backend without editing or rebuilding it. First try each command **directly** against port 18081 so you know what Envoy should receive later.

| Set with `sh lab.sh fault stable …` | Direct evidence |
|---|---|
| `status=500` or `status=503` | `curl -i http://127.0.0.1:18081/echo/test` returns that HTTP status |
| `delay_ms=3000` | `curl -s -o /dev/null -w '%{time_total}\n' http://127.0.0.1:18081/echo/test` takes about 3 s |
| `healthy=false` | `curl -i http://127.0.0.1:18081/health` returns `503`; ordinary paths keep their configured status |
| `reset=true` | `curl -v http://127.0.0.1:18081/echo/test` fails before receiving HTTP response headers |
| `clear` | `/health` and ordinary paths return `200` with no injected delay or reset |

Settings accumulate; use `clear` **between rows** unless combining faults on purpose. The same commands work for `canary`. With no settings, `sh lab.sh fault stable` shows the current fault state and monotonic `requests` and `writes` counters. `/health` does not count as an application request. Every fixed-length `POST` increments `writes` **before** any injected failure, so an error does not imply the write did not happen. The echo includes the actual method, path, headers (secrets redacted), and backend identity.

## Lab 1 — Static reverse proxy

**Goal:** Trace `listener → filter chain → HTTP connection manager → route → cluster → endpoint`.

1. Write `.state/work/lab1.yaml`. Under `static_resources.listeners`, bind `0.0.0.0:8080` and add a filter chain with `envoy.filters.network.http_connection_manager` (`envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager`). Set `stat_prefix`, an inline `route_config` with domains `["*"]`, and the `envoy.filters.http.router` filter (`envoy.extensions.filters.http.router.v3.Router`). Match prefix `/echo/` and route it to `healthy_upstreams`. No catch-all route: `/missing` must fail.
2. Define `healthy_upstreams` under `static_resources.clusters`: `type: STRICT_DNS`, `dns_lookup_family: V4_ONLY`, `connect_timeout: 1s`, `dns_refresh_rate: 2s`, `lb_policy: ROUND_ROBIN`. Put both `stable:8080` and `canary:8080` in `load_assignment`. Add a stdout access log to the HCM and the standard admin block.
3. Run your draft and probe it. If you get stuck, compare it with [the Lab 1 checkpoint](configs/lab1/static-reverse-proxy.yaml); you can also run the checkpoint unchanged to rule out a fixture problem.

```sh
sh lab.sh run .state/work/lab1.yaml
for i in $(seq 1 10); do curl -fsS http://127.0.0.1:8080/echo/lab1 | jq -r .service; done
curl -i http://127.0.0.1:8080/missing
sh lab.sh admin /config_dump | jq -r '.configs[]."@type"'
sh lab.sh admin /clusters | grep '^healthy_upstreams::'
```

Both backends should receive requests; `/missing` returns a local `404` (`NR`, no upstream host). Read `/config_dump` for the configured hostnames and `/clusters` for the resolved endpoints. Stop canary with `sh lab.sh compose stop canary`, repeat the calls and inspect `/clusters` immediately and after a few DNS refreshes. An old address may fail before DNS removes it; a failed refresh can also retain last-known addresses. Restore with `sh lab.sh up canary` and watch it return.

**Discovery drill:** For a `STATIC` comparison, replace hostnames with current container IPs (copy from `/clusters` or run `sh lab.sh compose exec -T stable hostname -i`) and remove DNS-only settings; restart a backend and note that STATIC does not learn a different IP. For `LOGICAL_DNS`, keep just one DNS endpoint, restore its hostname, and compare the logical host with the resolved IPs from `STRICT_DNS`. Restore your two-host baseline. Explain why a route names a cluster, not a particular host.

## Lab 2 — Virtual hosts and HTTP routing

**Goal:** Predict the selected virtual host and the first matching route. Start from Lab 1; create `.state/work/lab2.yaml` and split the upstreams into `api_stable` and `api_canary`, each with one endpoint. Set `ignore_port_in_host_matching: true` and give the `api` virtual host domains `[api.lab]`. Implement the rules in this order:

| Match for `api.lab` | Action |
|---|---|
| Header `x-user-group: beta` | Canary, before any other path rule |
| Prefix `/v1/`, prefix `/v2/` | Stable, canary respectively |
| Exact `/catalog` and `preview=1` query parameter | Canary |
| Safe regex `/items/[0-9]+` | Stable |
| Prefix `/legacy/` | `301` redirect to `/v1/` preserving the suffix |
| Exact `/public/catalog` | Stable; rewrite to `/internal/catalog`; overwrite `x-lab-routed: catalog` |
| Catch-all `/` | `weighted_clusters` 90 stable / 10 canary |

In a separate wildcard virtual host, respond with `direct_response: {status: 421}`. Use `generate_request_id: true`, echo `%REQ(X-REQUEST-ID)%` into an `x-lab-request-id` response header, and log it with `%REQ(:AUTHORITY)%` and `%ROUTE_NAME%`. Name routes `api/...` or `reject/...` so the log identifies both host and route. The [Lab 2 checkpoint](configs/lab2/virtual-hosts-and-http-routing.v2.yaml) shows these fields. The [subset variant](configs/lab2/virtual-hosts-and-http-routing.v1.yaml) is a separate comparison, not the weighted solution.

```sh
sh lab.sh run .state/work/lab2.yaml
base=http://127.0.0.1:8080
curl -fsS -H 'Host: api.lab' "$base/v1/test" | jq .service     # stable
curl -fsS -H 'Host: api.lab' "$base/v2/test" | jq .service     # canary
curl -fsS -H 'Host: api.lab' -H 'x-user-group: beta' "$base/v1/test" | jq .service  # canary
curl -fsS -H 'Host: api.lab' "$base/catalog?preview=1" | jq .service  # canary
curl -fsS -H 'Host: api.lab' "$base/items/42" | jq .service    # stable; log route api/items
curl -i -H 'Host: api.lab' "$base/legacy/part"                 # 301, Location ends in /v1/part
curl -i -H 'Host: api.lab' -H 'x-lab-routed: spoofed' "$base/public/catalog"
curl -i -H 'Host: other.lab' "$base/"                          # 421
for i in $(seq 1 1000); do curl -fsS -H 'Host: api.lab' "$base/rollout" | jq -r .service; done | sort | uniq -c
sh lab.sh compose logs --tail=10 envoy stable
```

Check that the backend received `/internal/catalog`, `x-lab-routed: catalog`, and the same request ID returned to the client. The weighted sample should be near 900/100, not exact. Move `api/beta` below `api/v1` and repeat the beta call: it now goes to stable. Restore the original order; compare why HTTP route precedence differs from TLS filter-chain selection in Lab 5.

## Lab 3 — Timeouts, retries, and failure budgets

**Goal:** Distinguish deadlines from retry amplification. Copy Lab 1 to `.state/work/lab3.yaml`; start with cleared faults and both backends running. Add the following routes **before** the Lab 1 `/echo/` route:

| Match | Policy |
|---|---|
| `/echo/deadline` (exact) | `timeout: 2s`, no retries |
| `/echo/retry` (exact) and `':method'` is `GET` | `timeout: 2s`; `retry_policy` with `num_retries: 2`, `per_try_timeout: 0.5s`, `retry_on: connect-failure,reset,retriable-status-codes`, `retriable_status_codes: [503]` |
| `/echo/retry` (exact), any method | `timeout: 2s`, no retries |

On the virtual host, set `include_request_attempt_count: true` and `include_attempt_count_in_response: true`. Add `%UPSTREAM_REQUEST_ATTEMPT_COUNT%` and `%DURATION%` to your log. To avoid a failed host when possible, add `retry_host_predicate` to the **GET** retry policy: name `envoy.retry_host_predicates.previous_hosts`, type `type.googleapis.com/envoy.extensions.retry.host.previous_hosts.v3.PreviousHostsPredicate`, with `host_selection_retry_max_attempts: 3`. The predicate is best-effort, not a guarantee of a distinct host on every attempt.

```sh
sh lab.sh run .state/work/lab3.yaml
base=http://127.0.0.1:8080
sh lab.sh fault stable delay_ms=3000
sh lab.sh fault canary delay_ms=3000
curl -sS -o /dev/null -w '%{http_code} %{time_total}\n' "$base/echo/deadline" # 504 at ~2 s
curl -i "$base/echo/retry"   # per-try expirations; inspect attempts and elapsed time
sh lab.sh admin '/stats?filter=upstream_rq_(timeout|per_try_timeout|retry)'
sh lab.sh fault stable clear
sh lab.sh fault canary clear
sh lab.sh fault stable status=503
sh lab.sh fault canary status=503
curl -i "$base/echo/retry"                   # final 503, three attempts
curl -i -d 'order=one' "$base/echo/retry"    # 503, one attempt, one write total across the pair
sh lab.sh fault stable
sh lab.sh fault canary
```

- Change both statuses to `500` and repeat GET: `500` is **not** in the configured status list. Change `retry_on` to `5xx` and observe the difference. Compare per-backend `requests`/`writes` deltas, not absolute counters.
- Clear both; set only `stable reset=true`. Send several GETs: they succeed via canary; some require a retry. Contrast this with a **connect** failure by temporarily pointing a separate cluster at `stable:8089` (closed port). Compare the access log details and `upstream_cx_connect_fail` versus `upstream_rq_rx_reset`. Refusal is immediate; a connect timeout is the limit on establishing the TCP connection, not the 2 s route deadline.
- Clear stable and set only `stable delay_ms=1500`. Run `seq 1 32 | xargs -P 8 -n 1 sh -c 'curl -sS -o /dev/null -w "%{http_code} %{time_total}\n" "http://127.0.0.1:8080/echo/retry?i=$1"' sh`. Compare `upstream_rq_retry`, `upstream_rq_per_try_timeout`, and request counters before and after. The configured upper bound is **one original plus two retries** per eligible request, not three retries.
- With both backends slow again, shorten the GET route to `1.2s` and rerun. The outer deadline includes connection, attempts, and backoff. Compare `curl --max-time 0.1 "$base/echo/retry"` (client cancellation, curl exit 28) with an Envoy-generated `504`. Use [Lab 9's deadline probe](labs/policy-and-grpc.md#lab-9--grpc-and-http2) to pass a gRPC deadline and compare its cap with the proxy's route timeout. Optional: enable `hedge_policy.hedge_on_per_try_timeout` on GET only and watch overlapping attempts.

Clear both faults when finished. Explain which deadline cuts off the third 500 ms attempt with a 1.2 s total budget, and why retrying a failed `POST` can duplicate work.

## Lab 4 — Health checks, outlier detection, and circuit breaking

**Goal:** Prove active health failure, passive ejection, and pool overflow separately. Copy Lab 1 to `.state/work/lab4.yaml`.

1. On `healthy_upstreams`, add an HTTP `health_checks` entry for `/health` with `timeout: 0.5s`, `interval: 1s`, `no_traffic_interval: 1s`, `unhealthy_threshold: 1`, `healthy_threshold: 1`. Set `common_lb_config.healthy_panic_threshold.value: 0` initially.
2. Add `outlier_detection`: `consecutive_5xx: 2`, `interval: 1s`, `base_ejection_time: 5s`, `max_ejection_percent: 50`, `successful_active_health_check_uneject_host: false`. The last field keeps a healthy health-check response from immediately undoing the passive ejection.
3. Add a separate route `/echo/pressure` (before `/echo/`) to a single-endpoint cluster `pressure` using `stable:8080`. Give it HTTP/1.1 upstream and `circuit_breakers.thresholds` for `priority: DEFAULT`, `max_connections: 1`, `max_pending_requests: 1`, `max_requests: 1`, `max_retries: 0`.

```sh
sh lab.sh run .state/work/lab4.yaml
base=http://127.0.0.1:8080
sh lab.sh fault stable healthy=false
curl -i http://127.0.0.1:18081/health         # 503; /echo/test still 200
sh lab.sh admin /clusters                    # stable gains failed_active_hc after a probe
sh lab.sh fault stable clear                 # wait until healthy again before the next fault
sh lab.sh fault canary status=503            # /health still 200
for i in $(seq 1 8); do curl -sS -o /dev/null -w '%{http_code}\n' "$base/echo/outlier"; done
sh lab.sh admin '/stats?filter=health_check\.|outlier_detection\.'
sh lab.sh admin /clusters                    # look for failed_outlier_check on canary
sh lab.sh fault canary clear                 # watch the ejection expire and traffic return
```

Next run `sh lab.sh fault stable delay_ms=1500` and `seq 1 12 | xargs -P 12 -n 1 sh -c 'curl -sS -o /dev/null -w "%{http_code} %{time_total}\n" "http://127.0.0.1:8080/echo/pressure?i=$1"' sh`. Look for fast `503`s with `UO` and `cluster.pressure.upstream_rq_pending_overflow`; slower requests got a connection or queued. Raise `max_pending_requests` to 4, rerun with a route timeout long enough to finish the queue, and compare. In HTTP/1.1, the connection/pending limits can trigger first; switch to an HTTP/2 app (Lab 9) to isolate the active-request cap. `max_retries` is a cluster-wide limit on **concurrent retries**, not a route's retry count.

Finally clear the delay and set both `healthy=false` (application responses still `200`). Wait for both active health flags. With panic disabled, expect `503` no healthy upstream. Change `healthy_panic_threshold.value` to `50`, rerun, wait until both hosts are marked unhealthy again, then check whether traffic reaches them and `lb_healthy_panic` increments. Panic behavior also depends on `fail_traffic_on_panic`. Clear both faults. Explain why ejecting every degraded host is not always an availability improvement.

## Lab 11 — Observability and incident diagnosis

**Goal:** Identify the failing layer from Envoy evidence before opening backend logs. Start with the Lab 1, 4, 7, and 8 configurations. Save a separate copy for each experiment and inject **one fault at a time**.

Use a stdout `typed_json_format` under the HCM access log. Start with this field set; use the [formatter reference](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/advanced/substitution_formatter.html) to interpret missing values and add TLS/method/byte fields:

```yaml
log_format:
  typed_json_format:
    ts: '%START_TIME%'
    request_id: '%REQ(X-REQUEST-ID)%'
    authority: '%REQ(:AUTHORITY)%'
    method: '%REQ(:METHOD)%'
    path: '%REQ(:PATH)%'
    protocol: '%PROTOCOL%'
    route: '%ROUTE_NAME%'
    code: '%RESPONSE_CODE%'
    flags: '%RESPONSE_FLAGS%'
    details: '%RESPONSE_CODE_DETAILS%'
    termination: '%CONNECTION_TERMINATION_DETAILS%'
    rx_bytes: '%BYTES_RECEIVED%'
    tx_bytes: '%BYTES_SENT%'
    duration_ms: '%DURATION%'
    upstream_ms: '%RESP(X-ENVOY-UPSTREAM-SERVICE-TIME)%'
    cluster: '%UPSTREAM_CLUSTER%'
    host: '%UPSTREAM_HOST%'
    attempts: '%UPSTREAM_REQUEST_ATTEMPT_COUNT%'
    sni: '%REQUESTED_SERVER_NAME%'
    downstream_tls: '%DOWNSTREAM_TLS_VERSION%'
    upstream_tls: '%UPSTREAM_TLS_VERSION%'
    transport_failure: '%UPSTREAM_TRANSPORT_FAILURE_REASON%'
```

| Incident | Repeatable trigger | Evidence to look for |
|---|---|---|
| No matching route | Lab 1: GET `/missing` | Local `404`, `NR`, no upstream |
| No healthy upstream | Lab 4: both `healthy=false`, panic disabled | `503`, `UH`, failed active health flags on resolved hosts |
| DNS failure | Lab 1: put `not-a-lab-service.invalid` in both endpoint addresses and run | DNS update failures and no resolved hosts, not active health failure |
| Connection refusal | Lab 1: use `stable:8089` for the only endpoint | `503`, upstream connection failure (`UF`), resolved address present |
| TLS validation failure | Lab 7: require the wrong **SAN** but keep correct SNI and CA | Upstream TLS transport failure, not DNS or HTTP policy |
| Upstream reset | Lab 1: `reset=true` on both backends, no retry | `503`, reset/disconnect before response headers; compare reset counter with connection failure |
| Route timeout | Lab 3: both `delay_ms=3000`, GET `/echo/deadline` | `504`, `UT`, latency near 2 s |
| Circuit-breaker overflow | Lab 4: run the pressure burst with small limits | `503`, `UO`, overflow counter |
| Authorization denial | Lab 8: valid JWT without admin permission | `403`, ext_authz denied counter, no app hit |
| Rate-limit rejection | Lab 8: exceed a route's local limit | `429`, rate-limit flag/detail/counter, no app hit |

Record the client status, log flags/details, counter delta, cluster state and smallest corrective change for each. Compare an actual backend `503` (`via_upstream`) with the Envoy-generated ones. `sh lab.sh admin /stats/prometheus` shows the Prometheus exposition; to scrape it without publishing admin, run:

```sh
sh lab.sh up prometheus
sh lab.sh compose exec -T prometheus wget -qO- 'http://127.0.0.1:9090/api/v1/query?query=up' | jq '.data.result'
```

After the first scrape interval the `envoy` target should report `1`. Stop the scraper with `sh lab.sh compose rm -sf prometheus` before replacing Envoy with `run`, then start it again to join the new namespace. For tracing, `sh lab.sh up otel` starts a local collector; use the [capstone's tracer configuration](labs/capstone.md#1-assemble-compose) and compare trace spans with the request ID across sidecars.

## What counts as done

For successful **and** failing requests, identify the listener/filter chain, route (if HTTP), selected cluster/endpoint, applicable deadlines, authenticated identity, and the log or counter that proves each conclusion. Explain what happens when the upstream, authorizer, or management server is unavailable. Use the [capstone](labs/capstone.md) to practice these checks without a service-mesh product generating the configuration for you.
