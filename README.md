# Envoy Study Labs for a Cloud Traffic Engineer

The fixtures are supplied; **you write the Envoy configuration**. Start with one proxy and two HTTP backends. Add protocols, policy, and a control plane as you need them. All exercises use Envoy's v3 API and the pinned image `envoyproxy/envoy:v1.40.2`.

Each lab has two parts: **set up the lab** with supplied fixtures, then **prepare your Envoy configuration** against the behavior and checks. Save your work in the [configuration directories](configs/README.md) so you can commit and revisit it.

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

## Lab architecture

```mermaid
flowchart LR
    Source["configs/labN/: your Envoy source"] --> Runner["lab.sh"]
    Runner --> Compose["Docker Compose reads compose.yaml"]
    Runner --> Applied[".state/work/: validated runtime copies"]
    Applied -->|read-only mount| Proxies["Ingress, sidecar and egress Envoys"]
    Compose -. starts .-> Proxies
    Compose -. starts .-> Fixtures["Backends, policy, protocol and xDS fixtures"]
    Client["Host client"] --> Proxies --> Fixtures
    Fixtures -. ADS in Lab 12 .-> Proxies
```

| Location | What belongs there |
|---|---|
| [`configs/`](configs/README.md) | Your bootstraps and portable xDS sources. Use `configs/labN/` for one lab and `configs/capstone/` for the capstone. Commit these files to retain your work. |
| `README.md`, [`labs/`](labs/) | Setup steps, exercises, and verification probes. |
| [`lab.sh`](lab.sh), [`compose.yaml`](compose.yaml) | The runner and the container definitions. Neither generates an Envoy answer. |
| [`fixtures/`](fixtures/), [`http/http_service.py`](http/http_service.py) | Supplied services, setup helpers and fault controls. The older `setup.sh` scripts are not part of this Compose workflow. |
| `.state/` | Ignored runtime state only: staged bootstraps, generated certificates, local xDS publications and publisher state, and the kind kubeconfig. Never make your configuration edits here. |

`lab.sh` always invokes Compose with this repository's project directory and `compose.yaml`. `up` starts named fixtures (default: `stable` and `canary`). `check` stages a temporary `.yaml` copy for the pinned Envoy image to validate. Envoy selects the parser by filename suffix, not by inspecting the contents. `run` and `proxy` do the same check first, then save the approved copy in `.state/work/`, mounted as `/etc/envoy/study` in the proxy. `run` recreates the primary Envoy; `proxy` starts or restarts the selected sidecar or egress Envoy. Editing the source does not edit the running copy: rerun `run` or `proxy` for bootstrap edits. Filesystem discovery and ADS have their own live-update paths in Lab 12. `down` removes only this Compose project's containers and networks; tracked configs and local state remain.

Clients on the host use loopback-published traffic ports. Inside Compose, Envoy uses service DNS names and **container** ports (for example `stable:8080`, not `127.0.0.1:18081`). In the mesh exercises, an app shares its sidecar's network namespace and can keep its own port on loopback. `mesh` is internal; the egress Envoy also joins `outside`, where it reaches the fake partner origins. The ADS server is a separate fixture: Envoy connects to `xds:18000`, while you publish desired state through `127.0.0.1:18001`.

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

Every bootstrap needs an admin listener on `127.0.0.1:9901` inside its Envoy container so the runner can check readiness. The host cannot connect to admin directly; `lab.sh admin` starts a temporary client in that proxy's network namespace. For the primary Envoy's traffic listeners, Compose publishes ports `8080`, `8443` and `10000` only on host loopback; bind the corresponding listener inside the container to `0.0.0.0` unless the exercise says otherwise.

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

### 1. Set up the lab

```sh
mkdir -p configs/lab1
sh lab.sh up stable canary
sh lab.sh fault stable clear
sh lab.sh fault canary clear
curl -fsS http://127.0.0.1:18081/echo/lab1 | jq -r .service
curl -fsS http://127.0.0.1:18082/echo/lab1 | jq -r .service
```

Expect `stable` and `canary`. The endpoints from Envoy are `stable:8080` and `canary:8080`.

### 2. Prepare your Envoy configuration

Create `configs/lab1/envoy.yaml`. On port `8080`, accept requests to `/echo/` and its descendants for any host. Distribute them round-robin across both DNS-discovered backends in one cluster. `/missing` must return an Envoy-generated `404` without an upstream attempt. Log the selected route and upstream address to stdout, and expose the lab admin listener.

Use the [bootstrap](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/bootstrap/v3/bootstrap.proto.html), [HTTP connection manager](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/http/http_conn_man/http_conn_man.html), and [service discovery](https://www.envoyproxy.io/docs/envoy/v1.40.2/intro/arch_overview/upstream/service_discovery.html) references. Start with one endpoint to trace the path, then add the second.

#### Check your work

```sh
sh lab.sh check configs/lab1/envoy.yaml
sh lab.sh run configs/lab1/envoy.yaml
for i in $(seq 1 10); do curl -fsS http://127.0.0.1:8080/echo/lab1 | jq -r .service; done
curl -i http://127.0.0.1:8080/missing
sh lab.sh admin /config_dump | jq -r '.configs[]."@type"'
sh lab.sh admin /clusters
sh lab.sh compose logs --tail=15 envoy
```

Both services should receive traffic, and the missing route should show `NR` and no upstream. Stop canary with `sh lab.sh compose stop canary`. Compare live hosts and request outcomes immediately and after a few DNS refreshes; a failed refresh may retain the last known address. Restore it with `sh lab.sh up canary`.

Compare STATIC with a literal container address and LOGICAL_DNS with a single DNS name. What changes if a container gets a new IP? Why does a route name a cluster rather than an endpoint? Save portable experiment variants in `configs/lab1/`; keep any copy with actual container IPs in `.state/`.

## Lab 2 — Virtual hosts and HTTP routing

**Goal:** Predict which virtual host and which route handle a request.

### 1. Set up the lab

```sh
mkdir -p configs/lab2
sh lab.sh up stable canary
sh lab.sh fault stable clear
sh lab.sh fault canary clear
```

The backends echo the actual request path and headers. `api.lab` and `other.lab` are test `Host` values and need no DNS records.

### 2. Prepare your Envoy configuration

Use your Lab 1 work as a starting point for `configs/lab2/envoy.yaml`. Design routes that meet this contract:

| Request | Expected result |
|---|---|
| `api.lab` with `x-user-group: beta` | Canary, even for `/v1/test` |
| `api.lab` with `/v1/…` or `/v2/…` | Stable or canary, respectively |
| `api.lab` with `/catalog?preview=1` | Canary |
| `api.lab` with `/items/42` | Stable via a route that accepts only numeric item IDs |
| `api.lab` with `/legacy/part` | `301` with a `Location` ending in `/v1/part` |
| `api.lab` with `/public/catalog` | Stable sees `/internal/catalog` and `x-lab-routed: catalog`, even if the caller sent a different value |
| `api.lab` with `/rollout` | About 90% stable and 10% canary across many requests |
| `other.lab` | Local `421`; no upstream request |

Make the same request ID visible at the backend, in the proxy log, and in an `x-lab-request-id` response header. Make the log identify the virtual host and route. Use the [route matching reference](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/http/http_conn_man/route_matching.html) to work out precedence and the difference between a rewrite and a redirect.

#### Check your work

```sh
sh lab.sh run configs/lab2/envoy.yaml
base=http://127.0.0.1:8080
curl -fsS -H 'Host: api.lab' "$base/v1/test" | jq .service
curl -fsS -H 'Host: api.lab' "$base/v2/test" | jq .service
curl -fsS -H 'Host: api.lab' -H 'x-user-group: beta' "$base/v1/test" | jq .service
curl -fsS -H 'Host: api.lab' "$base/catalog?preview=1" | jq .service
curl -fsS -H 'Host: api.lab' "$base/items/42" | jq .service
curl -i -H 'Host: api.lab' "$base/legacy/part"
curl -i -H 'Host: api.lab' -H 'x-lab-routed: spoofed' "$base/public/catalog"
curl -i -H 'Host: other.lab' "$base/"
for i in $(seq 1 1000); do curl -fsS -H 'Host: api.lab' "$base/rollout" | jq -r .service; done | sort | uniq -c
sh lab.sh compose logs --tail=15 envoy
```

The weighted split won't be exactly 900/100. Change the route order so the beta request for `/v1/test` goes to stable without changing match conditions. Predict the result before testing, then restore the required behavior.

## Lab 3 — Timeouts, retries, and failure budgets

**Goal:** Distinguish deadlines from retry amplification and prove that a failed write isn't replayed.

### 1. Set up the lab

```sh
mkdir -p configs/lab3
sh lab.sh up stable canary
sh lab.sh fault stable clear
sh lab.sh fault canary clear
sh lab.sh fault stable
```

The fixture can return HTTP errors, delay a response, or reset the connection. Its `writes` counter increments before a `POST` returns, including when the client gets an error. Read it before and after the write.

### 2. Prepare your Envoy configuration

Build `configs/lab3/envoy.yaml` from your Lab 1 baseline. Meet these policies for both backends:

| Request | Required behavior |
|---|---|
| `/echo/deadline` | 2 s end-to-end route deadline with no retries |
| `GET /echo/retry` | 2 s total, 500 ms per try, at most two retries; retry connection failures, resets, and HTTP `503`, but not HTTP `500` |
| `POST /echo/retry` | One attempt; never replay the write |

Expose attempt count and timing in logs or response headers. Work out how to prefer an untried host when retrying, and which deadlines still apply after selecting another host. Use the [router's timeout and retry notes](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/http/http_filters/router_filter.html) and the [route API](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/route/v3/route_components.proto.html).

#### Check your work

```sh
sh lab.sh run configs/lab3/envoy.yaml
base=http://127.0.0.1:8080
sh lab.sh fault stable delay_ms=3000
sh lab.sh fault canary delay_ms=3000
curl -sS -o /dev/null -w '%{http_code} %{time_total}\n' "$base/echo/deadline"
curl -i "$base/echo/retry"
sh lab.sh admin '/stats?filter=upstream_rq_(timeout|per_try_timeout|retry)'
sh lab.sh fault stable clear
sh lab.sh fault canary clear
sh lab.sh fault stable status=503
sh lab.sh fault canary status=503
curl -i "$base/echo/retry"
sh lab.sh fault stable
sh lab.sh fault canary
curl -i -d 'order=one' "$base/echo/retry"
sh lab.sh fault stable
sh lab.sh fault canary
```

Expect `504` near 2 s for `/echo/deadline`. With both apps returning `503`, expect three GET attempts but only one POST write across the pair. Change both statuses to `500` and show how the retry result differs.

- Clear both, then inject `reset=true` on stable alone. Contrast a reset with a connection request to a closed upstream port (`stable:8089`); compare `upstream_rq_rx_reset` with `upstream_cx_connect_fail`.
- Clear stable, set `delay_ms=1500` on it only, and run `seq 1 32 | xargs -P 8 -n 1 sh -c 'curl -sS -o /dev/null -w "%{http_code} %{time_total}\n" "http://127.0.0.1:8080/echo/retry?i=$1"' sh`. Compare retry counters with the combined backend request count; one original plus two retries is the maximum per eligible request.
- Shorten the GET route to `1.2s` with both backends slow. Explain which deadline cuts off the third attempt. Compare an Envoy `504` with `curl --max-time 0.1 "$base/echo/retry"`, which cancels on the client. Lab 9 adds a client-supplied gRPC deadline. Optionally compare hedging with sequential retries.

Clear both faults when finished.

## Lab 4 — Health checks, outlier detection, and circuit breaking

**Goal:** Prove active health failure, passive ejection, and pool overflow separately.

### 1. Set up the lab

```sh
mkdir -p configs/lab4
sh lab.sh up stable canary
sh lab.sh fault stable clear
sh lab.sh fault canary clear
curl -fsS http://127.0.0.1:18081/health
curl -fsS http://127.0.0.1:18082/health
```

`healthy=false` fails `/health` only; setting `status=503` fails ordinary requests only. Neither setting stops the fixture.

### 2. Prepare your Envoy configuration

Create `configs/lab4/envoy.yaml` from your Lab 1 baseline. Meet these conditions:

1. Exclude a host shortly after active HTTP probes to `/health` fail; once it recovers, serve requests from it again.
2. Eject a host for about five seconds after two consecutive application `503`s even if its health endpoint is still healthy. Permit one host to be ejected and explain how active probes affect recovery.
3. Keep the pressure test separate: send `/echo/pressure` to an HTTP/1.1 cluster containing only `stable:8080`. Give it one connection and at most one waiting request initially. Decide which settings govern active requests and concurrent retries and why they aren't the same as a route's retry count.

Leave panic routing disabled initially. Consult [health checking](https://www.envoyproxy.io/docs/envoy/v1.40.2/intro/arch_overview/upstream/health_checking.html), [outlier detection](https://www.envoyproxy.io/docs/envoy/v1.40.2/intro/arch_overview/upstream/outlier.html), and [circuit breaking](https://www.envoyproxy.io/docs/envoy/v1.40.2/intro/arch_overview/upstream/circuit_breaking.html).

#### Check your work

```sh
sh lab.sh run configs/lab4/envoy.yaml
base=http://127.0.0.1:8080
sh lab.sh fault stable healthy=false
curl -i http://127.0.0.1:18081/health
sh lab.sh admin /clusters
```

Wait for stable to fail its active health check. Clear it with `sh lab.sh fault stable clear` and wait for recovery before testing passive ejection:

```sh
sh lab.sh fault canary status=503
for i in $(seq 1 8); do curl -sS -o /dev/null -w '%{http_code}\n' "$base/echo/outlier"; done
sh lab.sh admin '/stats?filter=health_check\.|outlier_detection\.'
sh lab.sh admin /clusters
sh lab.sh fault canary clear
```

Identify the distinct active-health and outlier flags, and verify canary re-enters after ejection. Then run the pressure test:

```sh
sh lab.sh fault stable delay_ms=1500
seq 1 12 | xargs -P 12 -n 1 sh -c 'curl -sS -o /dev/null -w "%{http_code} %{time_total}\n" "http://127.0.0.1:8080/echo/pressure?i=$1"' sh
sh lab.sh admin '/stats?filter=upstream_rq_pending_overflow'
```

Fast `503`s with `UO` are overflows; slower results used a connection or queued. Repeat with room for four queued requests and a route deadline long enough to finish the queue. Clear the delay, fail `/health` on both hosts, and compare panic disabled with a 50% panic threshold. Record what happens to traffic and `lb_healthy_panic`, then clear both faults again.

## Lab 11 — Observability and incident diagnosis

**Goal:** Identify the failing layer from Envoy evidence before opening backend logs.

### 1. Set up the lab

```sh
mkdir -p configs/lab11
sh lab.sh up stable canary
sh lab.sh fault stable clear
sh lab.sh fault canary clear
```

Reuse the fixture setup in Labs 7 and 8 for TLS and auth faults. Prometheus runs in the primary Envoy's network namespace; start it only after deploying an Envoy. The optional `otel` fixture listens on `otel:4317` and prints received traces.

### 2. Prepare your Envoy configuration

Write `configs/lab11/envoy.yaml` using your Lab 1 config and build a structured JSON access log. Include timestamp, request ID, authority, method, path, protocol, route, HTTP status, flags and response details, bytes, timings, upstream cluster, host and attempt count. Add the downstream/upstream TLS evidence needed to distinguish a handshake failure from an application error. Use the [formatter reference](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/advanced/substitution_formatter.html). Apply your log design to copies of your Lab 3, 4, 7 and 8 configs under `configs/lab11/` where needed.

#### Check your work

Inject one failure at a time:

| Incident | Trigger | Evidence to look for |
|---|---|---|
| No matching route | Lab 1: GET `/missing` | Local `404`, `NR`, no upstream |
| No healthy upstream | Lab 4: both `healthy=false`, panic disabled | `503`, `UH`, failed active health flags on resolved hosts |
| DNS failure | Lab 1: use `not-a-lab-service.invalid` for both endpoint addresses | DNS update failures and no resolved hosts, not active health failure |
| Connection refusal | Lab 1: use `stable:8089` as the only upstream | `503`, `UF`, resolved address present |
| TLS verification failure | Lab 7: require the wrong SAN but keep correct SNI and CA | Upstream TLS transport failure, not DNS or HTTP policy |
| Upstream reset | Lab 1: `reset=true` on both backends, no retry | `503`, reset/disconnect before response headers |
| Route timeout | Lab 3: both `delay_ms=3000`, GET `/echo/deadline` | `504`, `UT`, latency near 2 s |
| Circuit-breaker overflow | Lab 4: burst against the pressure route | `503`, `UO`, overflow counter |
| Authorization denial | Lab 8: valid JWT without admin permission | `403`, authorization-denied counter, no app hit |
| Rate-limit rejection | Lab 8: exceed a route's local limit | `429`, rate-limit flag/detail/counter, no app hit |

Record the status, log flags/details, counter delta, cluster state and smallest corrective change. Compare a backend `503` (`via_upstream`) with the Envoy-generated ones. Clear each fault before moving on.

```sh
sh lab.sh run configs/lab11/envoy.yaml
sh lab.sh admin /stats/prometheus
sh lab.sh up prometheus
sh lab.sh compose exec -T prometheus wget -qO- 'http://127.0.0.1:9090/api/v1/query?query=up' | jq '.data.result'
```

The `envoy` target should report `1` after the first scrape. Before replacing Envoy, stop and remove the scraper with `sh lab.sh compose rm -sf prometheus`; restart it to join the new namespace. Optionally, start `otel` with `sh lab.sh up otel` and design your own Envoy trace export using the [OpenTelemetry tracer reference](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/trace/v3/opentelemetry.proto.html). Correlate trace IDs across sidecars without logging credentials.

## What counts as done

For successful **and** failing requests, identify the listener/filter chain, route (if HTTP), selected cluster/endpoint, applicable deadlines, authenticated identity, and the log or counter that proves each conclusion. Explain what happens when the upstream, authorizer, or management server is unavailable. Use the [capstone](labs/capstone.md) to practice these checks without a service-mesh product generating the configuration for you.
