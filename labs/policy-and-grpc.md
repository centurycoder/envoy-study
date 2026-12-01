# HTTP policy and gRPC

Run commands from the repository root with Docker and Docker Compose v2. Lab 8
also uses `curl` and `jq`; Lab 9 uses `grpcurl`. For both labs, author your own
Envoy v3 bootstrap: bind the listener to `0.0.0.0:8080` **inside** the container,
and bind the admin socket to `127.0.0.1:9901` inside the container. Host clients
use `127.0.0.1:8080`; use `sh lab.sh admin` for admin queries. Run one bootstrap
at a time: `sh lab.sh run FILE` replaces the primary Envoy.

## Lab 8 — HTTP authorization, JWT, and rate limiting

**Role:** Ingress. **Goal:** Authenticate before authorizing, then enforce a
route-specific quota before proxying to the application.

### 1. Set up the lab

```sh
mkdir -p configs/lab8
sh lab.sh up stable authz jwks
sh lab.sh fault stable clear
curl -fsS http://127.0.0.1:18081/health
sh lab.sh compose --profile exercises logs authz jwks
```

Wait for both policy services to log that they are listening. `stable:8080` is
the HTTP application; `jwks:8080` serves the public key, and `authz:8080` serves
HTTP authorization decisions. Neither policy service is published to the host.
The following command reads the public JWKS from inside its container:

```sh
sh lab.sh compose --profile exercises exec -T jwks python -c \
  'from urllib.request import urlopen; print(urlopen("http://127.0.0.1:8080/.well-known/jwks.json").read().decode())'
```

Expect one RSA `RS256` key with `kid` `envoy-study`. The signing key is generated
on each JWKS service start and never served. If `jwks` restarts, mint fresh
JWTs and re-run your Envoy bootstrap to flush any cached keys. These credentials
and plaintext fixture connections are for the isolated lab only.

### 2. Prepare your Envoy configuration

Author `configs/lab8/envoy.yaml`. Use Compose DNS to reach the HTTP/1 endpoints
`stable:8080`, `jwks:8080`, and `authz:8080`. Give each route a name; proxy
only the three exact paths below to `stable`, without rewriting them. Other
paths get a direct 404. Keep active health probes off `stable` so its counter
measures client traffic in the checks below.

| Route | Authentication | External authorization | Local quota |
| --- | --- | --- | --- |
| `/public` | Anonymous | No check | Unmetered |
| `/user` | Verified JWT required | No check | Two requests per 60-second refill |
| `/admin` | Verified JWT required | Check each authenticated request | Eight requests per 60-second refill |

Design the HTTP filter chain around this trust boundary: strip all client
values for `x-lab-sub`, `x-lab-role`, and `x-envoy-auth-failure-mode-allowed`
on every route, then authenticate, authorize, apply quota, and finally route.
Route selection must not depend on identity headers; authorization must not
clear the route cache.

- **JWT contract:** Accept tokens only from `Authorization: Bearer …` on the
  protected routes. Require issuer `https://issuer.envoy-study.test`, audience
  `envoy-study-api`, and an expiration. Fetch keys at
  `http://jwks:8080/.well-known/jwks.json` with a one-second fetch timeout and
  cache them for 60 seconds. Expose verified `sub` and `role` as `x-lab-sub`
  and `x-lab-role`, respectively; do not forward verified bearer tokens.
- **Authorization contract:** Check against `http://authz:8080` with a
  one-second timeout. Prefix the original path with `/check` for the checker
  only and explicitly allowlist the two identity headers in the check request.
  The fixture permits only `GET /check/admin` with `x-lab-sub: alice` and
  `x-lab-role: admin`; other identities, paths, or methods receive 403. Start
  fail-closed: a checker error returns 503, not the normal denial status.
- **Quota contract:** The two protected routes have independent, fully
  enforced budgets shared across connections in this Envoy process. Each
  refill replenishes the full route budget; exhausted routes return 429.
  Use distinct statistics prefixes so you can identify each route's quota.
- **Evidence:** Log path, response code, response-code details, and upstream
  host to stdout, but never log the Authorization header.

Use the Envoy v1.40.2 references for
[header mutation](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/http/http_filters/header_mutation_filter),
[JWT authentication](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/http/http_filters/jwt_authn_filter),
[external authorization](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/http/http_filters/ext_authz_filter),
[local rate limiting](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/http/http_filters/local_rate_limit_filter), and
[access logging](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/observability/access_log/usage).
Investigate which policies belong on routes versus the listener and how a
bucket can be enabled for measurement without actually rejecting traffic.

Validate and run:

```sh
sh lab.sh check configs/lab8/envoy.yaml
sh lab.sh run configs/lab8/envoy.yaml
```

#### Verify identity, spoofing, and quota

```sh
base=http://127.0.0.1:8080
mint() { sh lab.sh compose --profile exercises exec -T jwks python jwks.py token "$1"; }
status() { curl -sS -o /dev/null -w '%{http_code}\n' "$@"; }
admin_jwt=$(mint admin)
user_jwt=$(mint user)

# Use with no other traffic to stable. The fixture counter excludes fault control.
blocked() {
  expected=$1; shift
  before=$(sh lab.sh fault stable | jq -er '.requests') || return 1
  actual=$(status "$@") || return 1
  after=$(sh lab.sh fault stable | jq -er '.requests') || return 1
  printf 'HTTP %s, expected %s; stable requests %s -> %s\n' "$actual" "$expected" "$before" "$after"
  [ "$actual" = "$expected" ] && [ "$before" = "$after" ]
}

# Anonymous public traffic works; injected identity headers do not reach stable.
curl -fsS "$base/public" -H 'x-lab-sub: alice' -H 'x-lab-role: admin' \
  -H 'x-envoy-auth-failure-mode-allowed: true' |
  jq -e '.service == "stable" and all(.headers[]; (.name | ascii_downcase) as $h |
    $h != "x-lab-sub" and $h != "x-lab-role" and $h != "x-envoy-auth-failure-mode-allowed")'

# Verified values replace the spoofed headers; stable receives no bearer token.
curl -fsS "$base/user" -H "Authorization: Bearer $user_jwt" \
  -H 'x-lab-sub: alice' -H 'x-lab-role: admin' -H 'x-lab-role: owner' |
  jq -e '.headers as $h |
    [$h[] | select((.name | ascii_downcase) == "x-lab-sub") | .value] == ["bob"] and
    [$h[] | select((.name | ascii_downcase) == "x-lab-role") | .value] == ["user"] and
    all($h[]; (.name | ascii_downcase) != "authorization")'

blocked 401 "$base/user"
blocked 401 "$base/admin?case=missing" -H 'x-lab-sub: alice' -H 'x-lab-role: admin'
blocked 401 "$base/user" -H 'Authorization: Bearer not-a-jwt'
for variant in bad-signature wrong-issuer expired no-exp; do
  negative_jwt=$(mint "$variant") || break
  blocked 401 "$base/user?case=$variant" -H "Authorization: Bearer $negative_jwt" || break
done
negative_jwt=$(mint wrong-audience)
blocked 403 "$base/user?case=wrong-audience" -H "Authorization: Bearer $negative_jwt"

blocked 403 "$base/admin?case=denied" -H "Authorization: Bearer $user_jwt" \
  -H 'x-lab-sub: alice' -H 'x-lab-role: admin'
status "$base/admin?case=allowed" -H "Authorization: Bearer $admin_jwt"  # 200
```

All `blocked` checks must show unchanged request counts. The invalid variants
are real JWTs: `bad-signature` uses a different RSA key with the same `kid`, and
the remaining negatives are signed by the published key with exactly the claim
problem named by the variant. The [Envoy v1.40.2 JWT filter](https://github.com/envoyproxy/envoy/blob/v1.40.2/source/extensions/filters/http/jwt_authn/filter.cc#L130-L131)
maps an audience mismatch to **403**, not 401. Distinguish that authentication
failure from the admin authorization 403 with response-code details and the `authz` service log:
only the latter should get a check request and an authz denial. A malformed,
unsigned, missing, expired, wrong-issuer, or wrongly signed credential is not an
application response.

Reset the in-process buckets, wait until `/public` returns 200, then run the
following burst together, before the next 60-second refill:

```sh
sh lab.sh run configs/lab8/envoy.yaml
status "$base/public"  # 200
status "$base/user" -H "Authorization: Bearer $user_jwt"  # 200
status "$base/user" -H "Authorization: Bearer $user_jwt"  # 200
blocked 429 "$base/user?case=limited" -H "Authorization: Bearer $user_jwt"
status "$base/admin" -H "Authorization: Bearer $admin_jwt"  # 200: separate budget
sh lab.sh admin '/stats?filter=jwt_authn%7Cext_authz%7Chttp_local_rate_limit'
sh lab.sh compose --profile exercises logs envoy authz stable
```

#### Verify authorization failure behavior

1. With the fail-closed bootstrap loaded, run
   `sh lab.sh compose --profile exercises stop authz`.
   `blocked 503 "$base/admin?case=authz-down" -H "Authorization: Bearer $user_jwt"`
   must pass. `/public` still returns 200. This is an authorization **error**,
   not a normal denial; inspect the `ext_authz` counters and Envoy logs.
2. While `authz` is stopped, switch to fail-open and have Envoy mark requests
   admitted because of an authorization error. Re-run with
   `sh lab.sh run configs/lab8/envoy.yaml`. The previously unauthorized but
   authenticated `user_jwt` now reaches `/admin` and the response echoes
   `x-envoy-auth-failure-mode-allowed: true`. Missing credentials still fail
   JWT authentication before ext_authz:

   ```sh
   curl -fsS "$base/admin?case=fail-open" -H "Authorization: Bearer $user_jwt" |
     jq -e 'any(.headers[]; (.name | ascii_downcase) == "x-envoy-auth-failure-mode-allowed" and .value == "true")'
   blocked 401 "$base/admin?case=fail-open-no-jwt"
   sh lab.sh admin '/stats?filter=ext_authz'
   ```

3. Restore the service with `sh lab.sh up authz`. Wait for it to listen and
   check that `blocked 403 "$base/admin?case=explicit-denial" -H "Authorization: Bearer $user_jwt"`
   succeeds even in fail-open mode. Failure
   mode does not turn a real 403 into a permit. Restore fail-closed behavior
   without the bypass marker, then run `sh lab.sh run configs/lab8/envoy.yaml`.
   Verify an admin JWT works again. If JWTs expired, mint new ones; if the
   fixture state is dirty, clear `stable` faults.

**Optional:** Add `envoy.filters.http.ratelimit` and a compatible external
rate-limit service for a quota shared across Envoy replicas. Contrast its
shared counter with the local token bucket; derive any identity descriptor
from an authenticated claim, not a client-supplied header.

**Interview drill:** Why do spoofed headers have to be stripped before
claims are supplied, and why must authorization run before routing? When
would fail-open be unacceptable?

## Lab 9 — gRPC and HTTP/2

**Role:** Ingress or sidecar. **Goal:** Proxy native gRPC, enforce per-method
deadline policy, and distinguish gRPC outcomes from HTTP transport outcomes.

### 1. Set up the lab

```sh
mkdir -p configs/lab9
sh lab.sh up grpc-lab
sh lab.sh compose --profile exercises logs grpc-lab
```

Wait for `envoystudy.lab.v1.LabService listening on 0.0.0.0:50051`. The fixture
listens on `grpc-lab:50051`; the direct host endpoint is `127.0.0.1:15051`.
It exposes gRPC reflection and the standard health service. Check the upstream
without Envoy first:

```sh
grpcurl -plaintext -d '{}' 127.0.0.1:15051 envoystudy.lab.v1.LabService/GetInfo
grpcurl -plaintext -d '{"service":"envoystudy.lab.v1.LabService"}' \
  127.0.0.1:15051 grpc.health.v1.Health/Check
```

Expect `serviceName: "grpc-lab"` and `status: "SERVING"`, respectively.
The separate [legacy `InfoService` host invocation](../grpc/README.md) is
unchanged; it uses a different proto and endpoint.

### 2. Prepare your Envoy configuration

Author `configs/lab9/envoy.yaml`. Accept HTTP/2 prior knowledge downstream
(`grpcurl -plaintext` uses h2c) and explicitly select HTTP/2 upstream to the
DNS endpoint `grpc-lab:50051` in cluster `grpc_lab`. No TLS or HTTP/1.1 Upgrade
is needed here. Install the router as the final HTTP filter. Configure active
gRPC health checks for `envoystudy.lab.v1.LabService`, with a one-second probe
timeout, two-second intervals even before traffic, and transitions after one
success or failure. Probes go straight to the cluster; do not expose health or
reflection through the listener.

| Route, in match order | Envoy cap with no client deadline | With a client deadline |
| --- | --- | --- |
| Exact `/envoystudy.lab.v1.LabService/Wait` | 2 seconds | Honor shorter deadlines; cap at 2 seconds |
| Exact `/envoystudy.lab.v1.LabService/Watch` | No total lifetime cap | Honor the supplied deadline without a cap |
| Prefix `/envoystudy.lab.v1.LabService/` | 5 seconds | Honor shorter deadlines; cap at 5 seconds |
| Catch-all | Direct 404 | Direct 404 |

Match only gRPC traffic on the three proxy routes and give them distinct
names. Disable the generic route request timer so it does not compete with
the per-method limits, retain stream idle detection, and leave retries off.
Use the Envoy v1.40.2 references for
[HTTP connection management](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/network/http_connection_manager/v3/http_connection_manager.proto),
[upstream protocol selection](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/upstreams/http/v3/http_protocol_options.proto),
[health checks](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/core/v3/health_check.proto), and
[route policy](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/route/v3/route_components.proto).
Investigate how route stream duration and the client `grpc-timeout` interact:
how do you leave client deadlines effective on `Watch` without introducing a
proxy lifetime cap for calls that omit them?

Log to stdout. Capture the path, route name, downstream and upstream
protocols, HTTP status, derived numeric gRPC status, raw `grpc-status` from
both headers and trailers, response flags, and response-code details. Use the
[v1.40.2 access log reference](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/observability/access_log/usage)
to find the operators. A derived gRPC status can fall back to an HTTP-based
code when the upstream never sent a `grpc-status`; retain raw fields so you
can tell what was actually sent.

```sh
sh lab.sh check configs/lab9/envoy.yaml
sh lab.sh run configs/lab9/envoy.yaml
sh lab.sh admin '/stats?filter=cluster.grpc_lab'
```

Before testing through Envoy, wait for the output to show
`cluster.grpc_lab.membership_healthy: 1` and positive `health_check.success`.
If the direct health call succeeds but Envoy's does not, check the exact
health service name, upstream HTTP/2 selection, and Compose DNS endpoint.

#### Exercise the routes and deadlines

Use the explicit lab proto with Envoy (reflection itself is not routed):

```sh
rpc() {
  method=$1; shift
  grpcurl -plaintext -import-path fixtures/grpc-lab -proto lab.proto "$@" \
    127.0.0.1:8080 "envoystudy.lab.v1.LabService/$method"
}

rpc GetInfo -d '{}'                                    # grpc-lab
rpc Watch -d '{"count":3,"intervalMs":100}'             # sequences 1, 2, 3
rpc GetInfo -d '{"reject":true}'                        # InvalidArgument; nonzero exit
rpc Wait -max-time 1 -d '{"delayMs":50}'                # delayMs 50; deadlineBudgetMs present
rpc Wait -max-time 0.5 -d '{"delayMs":5000}'            # client DeadlineExceeded near 0.5 s
rpc Wait -d '{"delayMs":5000}'                          # Envoy DeadlineExceeded near 2 s
sh lab.sh compose logs envoy
```

The successful `Wait` reports the deadline budget the upstream saw **at
entry** (positive, roughly one second), not the budget left when the response
arrived. The half-second client can cancel before Envoy emits any reply; only
expect a client-side `DeadlineExceeded` in that case. The call with no client
deadline isolates the `Wait` route's Envoy timer: look for `grpc-status` 4 and
response-code detail `max_duration_timeout`. The configured proxy cap limits
time spent in Envoy; it is not evidence that Envoy injected a gRPC deadline on
an upstream request without a client deadline.

Look for HTTP/2 on both hops. Successful unary and stream calls log HTTP 200
and gRPC status 0. `GetInfo` with `reject: true` logs HTTP 200 and gRPC status
3 (`INVALID_ARGUMENT`): HTTP successfully transported the application's
error. A normal gRPC stream sends `grpc-status` in final trailers; a
trailers-only gRPC reply can carry it in the initial header block.

#### Force and recover from an upstream reset

In the shell with `rpc`, start a long stream. Do not supply a client deadline:

```sh
rpc Watch -d '{"count":300,"intervalMs":500}'
```

After the first `sequence` is printed, run this from a second shell at the
repository root, while the stream is still printing messages:

```sh
sh lab.sh compose --profile exercises kill -s SIGKILL grpc-lab
sh lab.sh compose logs envoy
```

The first message proves the stream was established before losing the
upstream. The call ends early with a nonzero exit and a transport error, not
an application rejection or a clean `grpc-status: 0` trailer. Find the `Watch`
log with `UC` (upstream connection termination) or `UR` (upstream remote reset)
and an upstream-reset detail after response start. The already-sent HTTP
status is still 200. Check the raw status fields: an abrupt reset may leave no
gRPC status on the wire, even if the derived formatter or client reports a
synthesized gRPC code. If all 300 messages arrived, repeat and kill sooner; if
none arrived, restore health and wait for the first message before killing.

Recover with `sh lab.sh up grpc-lab`, wait for `membership_healthy: 1`, and
repeat the short `Watch`. It must deliver all messages and finish with
`grpc-status: 0`. If you want to distinguish liveness from protocol health,
temporarily change the health check's service name to an unregistered name: the
direct `GetInfo` remains reachable but the Envoy endpoint becomes unhealthy.
Restore the correct name and re-run your bootstrap afterward.

**Optional:** Use `envoy.filters.http.grpc_web` before the router to adapt a
browser gRPC-Web client. This is separate from gRPC–JSON transcoding; it does
not turn arbitrary JSON into native gRPC.

**Interview drill:** Why can HTTP 200 coexist with `INVALID_ARGUMENT`, a
proxy-generated deadline, or a mid-stream transport reset? Which log fields
and raw trailers distinguish the three?
