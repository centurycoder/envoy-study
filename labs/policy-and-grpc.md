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

### Start the fixtures

```sh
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

### Build the policy bootstrap

Save your config as `configs/lab8.yaml`. Use an HTTP connection manager (`AUTO`)
with named routes and three HTTP/1 clusters with Compose DNS endpoints: `stable`
→ `stable:8080`, `jwks` → `jwks:8080`, `authz` → `authz:8080`. Use `STRICT_DNS`
and matching `load_assignment.cluster_name` values. Route exact paths `/public`,
`/user`, and `/admin` to `stable`; return a direct `404` otherwise. Do not
rewrite paths or match routes on identity headers. For this exercise keep
`stable` free of active health probes so its request counter can prove which
client requests reached it.

Use these HTTP filters in this order; their `typed_config` types below are
under `type.googleapis.com/envoy.extensions.filters.http.`:

1. `envoy.filters.http.header_mutation` (`header_mutation.v3.HeaderMutation`):
   use `mutations.request_mutations` with a `remove` entry for each of
   `x-lab-sub`, `x-lab-role`, and `x-envoy-auth-failure-mode-allowed`. Strip all
   client-supplied values, even on `/public`.
2. `envoy.filters.http.jwt_authn` (`jwt_authn.v3.JwtAuthentication`): define
   `providers.lab` with `issuer: https://issuer.envoy-study.test`, `audiences`
   containing `envoy-study-api`, `require_expiration: true`, and `forward: false`.
   Set `from_headers` to `name: authorization` with `value_prefix: "Bearer "`
   so a query parameter is not a token source. Set `remote_jwks.http_uri` to
   `uri: http://jwks:8080/.well-known/jwks.json`, `cluster: jwks`, `timeout: 1s`,
   and `remote_jwks.cache_duration: 60s`. In `claim_to_headers`, map `claim_name`
   `sub` to `header_name` `x-lab-sub` and `role` to `x-lab-role`. These are
   verified claims, not appended client values. Use two `rules` with `match.path`
   `/user` and `/admin` and `requires.provider_name: lab` for both. `/public`
   needs no JWT rule; do not disable the entire filter chain for it.
3. `envoy.filters.http.ext_authz` (`ext_authz.v3.ExtAuthz`): set
   `http_service.server_uri` to `uri: http://authz:8080`, `cluster: authz`,
   `timeout: 1s`. Use `http_service.path_prefix: /check` so the checker receives
   `GET /check/admin`, and allowlist `x-lab-sub` and `x-lab-role` with
   `allowed_headers.patterns` (one `exact` entry per header). Keep
   `clear_route_cache: false`. Start with `failure_mode_allow: false` and
   `status_on_error.code: ServiceUnavailable` (HTTP 503). On the `/public` and
   `/user` routes, use `typed_per_filter_config` keyed by
   `envoy.filters.http.ext_authz` with type `ext_authz.v3.ExtAuthzPerRoute` and
   `disabled: true`. Leave the filter enabled on `/admin`. The checker allows
   only `GET /check/admin` with `x-lab-sub: alice` and `x-lab-role: admin`;
   other identity, path, or method checks return 403.
4. `envoy.filters.http.local_ratelimit` (`local_ratelimit.v3.LocalRateLimit`):
   supply a listener-level `stat_prefix`, but no listener-level bucket. On
   `/user` and `/admin` use `typed_per_filter_config` keyed by this filter name,
   with the same type, distinct `stat_prefix` values, and `token_bucket` values
   `max_tokens: 2` and `max_tokens: 8` respectively. Refill at rates of two and
   eight tokens per minute (`tokens_per_fill` equal to `max_tokens`,
   `fill_interval: 60s`).
   In **each** per-route config, set `filter_enabled.default_value` and
   `filter_enforced.default_value` to `numerator: 100` and `denominator: HUNDRED`.
   Leave `/public` unmetered and the buckets shared across downstream connections
   within this Envoy process. The default rejection status is 429.
5. `envoy.filters.http.router` (`router.v3.Router`) must be last.

Add a stdout access log (`envoy.access_loggers.stdout` with type
`type.googleapis.com/envoy.extensions.access_loggers.stream.v3.StdoutAccessLog`)
with request path, `%RESPONSE_CODE%`, `%RESPONSE_CODE_DETAILS%`, and
`%UPSTREAM_HOST%`. Do not log the Authorization header. Validate and run:

```sh
sh lab.sh check configs/lab8.yaml
sh lab.sh run configs/lab8.yaml
```

### Verify identity, spoofing, and quota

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
following burst together (it takes 30 seconds to regain one `/user` token):

```sh
sh lab.sh run configs/lab8.yaml
status "$base/public"  # 200
status "$base/user" -H "Authorization: Bearer $user_jwt"  # 200
status "$base/user" -H "Authorization: Bearer $user_jwt"  # 200
blocked 429 "$base/user?case=limited" -H "Authorization: Bearer $user_jwt"
status "$base/admin" -H "Authorization: Bearer $admin_jwt"  # 200: separate budget
sh lab.sh admin '/stats?filter=jwt_authn%7Cext_authz%7Chttp_local_rate_limit'
sh lab.sh compose --profile exercises logs envoy authz stable
```

### Verify authorization failure behavior

1. With the fail-closed bootstrap loaded, run
   `sh lab.sh compose --profile exercises stop authz`.
   `blocked 503 "$base/admin?case=authz-down" -H "Authorization: Bearer $user_jwt"`
   must pass. `/public` still returns 200. This is an authorization **error**,
   not a normal denial; inspect the `ext_authz` counters and Envoy logs.
2. While `authz` is stopped, edit the authz filter to
   `failure_mode_allow: true` and `failure_mode_allow_header_add: true`, then
   `sh lab.sh run configs/lab8.yaml`. The previously unauthorized but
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
   check that `blocked 403 "$base/admin?case=explicit-denial" -H
   "Authorization: Bearer $user_jwt"` succeeds even in fail-open mode. Failure
   mode does not turn a real 403 into a permit. Put the bootstrap back to
   `failure_mode_allow: false` and remove `failure_mode_allow_header_add`, then
   `sh lab.sh run configs/lab8.yaml`. Verify an admin JWT works again. If JWTs
   expired, mint new ones; if the fixture state is dirty, clear `stable` faults.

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

### Start and check the fixture

```sh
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

### Build the gRPC bootstrap

Save your config as `configs/lab9.yaml`.

- Downstream: use the HTTP connection manager on port 8080 with `codec_type:
  AUTO` (detects the HTTP/2 prior-knowledge preface), and the router as the last
  HTTP filter. No TLS or HTTP/1.1 Upgrade is needed for this plaintext localhost
  lab; `grpcurl -plaintext` uses h2c.
- Upstream: make a `STRICT_DNS` cluster `grpc_lab` with `load_assignment` for
  `grpc-lab:50051`. Under `typed_extension_protocol_options`, use key
  `envoy.extensions.upstreams.http.v3.HttpProtocolOptions`, type
  `type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions`,
  and `explicit_http_config.http2_protocol_options: {}`. Enabling HTTP/2
  downstream does not automatically enable it upstream.
- Active health check: under `clusters[].health_checks`, set `timeout: 1s`,
  `interval: 2s`, `no_traffic_interval: 2s`, `healthy_threshold: 1`,
  `unhealthy_threshold: 1`, and
  `grpc_health_check.service_name: envoystudy.lab.v1.LabService`. The health
  probe goes directly to the cluster; reflection and health need not be routed
  to downstream clients.
- Routes, in order (all three proxy to `grpc_lab` with `route.timeout: 0s` so
  the generic request timer does not compete with the limits below). Set
  `match.grpc: {}` on each and give each route a distinct `name`:
  1. Exact `/envoystudy.lab.v1.LabService/Wait`: set
     `route.max_stream_duration.max_stream_duration: 2s` and
     `route.max_stream_duration.grpc_timeout_header_max: 2s`. Envoy limits a
     call with no client deadline to two seconds, and honors an earlier
     `grpc-timeout` on a call that has one.
  2. Exact `/envoystudy.lab.v1.LabService/Watch`: set both fields above to
     `0s`. There is no total lifetime cap without a client deadline; `0s` in
     `grpc_timeout_header_max` still honors a supplied client deadline. Leave
     the HCM stream idle timeout enabled. Do not enable retries for these tests.
  3. Prefix `/envoystudy.lab.v1.LabService/` for the other methods: set
     `route.max_stream_duration.max_stream_duration: 5s` and
     `route.max_stream_duration.grpc_timeout_header_max: 5s`. Return a direct
     404 on an additional catch-all route after the gRPC routes.
- Log to stdout as in Lab 8. Include `%REQUEST_HEADER(:PATH)%`, `%ROUTE_NAME%`,
  `%PROTOCOL%`, `%UPSTREAM_PROTOCOL%`, `%RESPONSE_CODE%`, `%GRPC_STATUS_NUMBER%`,
  `%RESPONSE_HEADER(grpc-status)%`, `%RESPONSE_TRAILER(grpc-status)%`,
  `%RESPONSE_FLAGS%`, and `%RESPONSE_CODE_DETAILS%`. The last two distinguish
  an upstream reset from an ordinary application error. Keep raw header/trailer
  fields as well as the derived gRPC status, which can fall back to a code
  inferred from the HTTP status when the server sends no `grpc-status`.

```sh
sh lab.sh check configs/lab9.yaml
sh lab.sh run configs/lab9.yaml
sh lab.sh admin '/stats?filter=cluster.grpc_lab'
```

Before testing through Envoy, wait for the output to show
`cluster.grpc_lab.membership_healthy: 1` and positive `health_check.success`.
If the direct health call succeeds but Envoy's does not, check the exact
`service_name`, upstream HTTP/2 options, and Compose DNS endpoint.

### Exercise the routes and deadlines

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

### Force and recover from an upstream reset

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
