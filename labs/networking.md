# Networking labs: TLS, sidecars, egress, and TCP

Run commands from the repository root with Docker Compose, a PEM-capable `curl`, `jq`, and OpenSSL 3 (`openssl version`; use an OpenSSL 3 installation if the system command lacks the client flags below). Python probes run inside the provided containers. Author v3 YAML for Envoy v1.40.2 in the `configs/` paths below; `.state/` contains generated PKI and applied copies, not your source. Keep each Envoy's admin interface on `127.0.0.1:9901` inside its container. Use the HTTP router as the final HTTP filter wherever you handle HTTP, and a short upstream connection timeout (about one second for these local fixtures). Labs 5 and 10 replace the primary Envoy config; Lab 7 extends the App A configuration from Lab 6.

Shared API references: [Envoy bootstrap and admin](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/bootstrap/v3/bootstrap.proto), [HTTP connection manager](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/network/http_connection_manager/v3/http_connection_manager.proto), and [access-log format operators](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/observability/access_log/usage).

The helper generates test-only keys; no public DNS or system trust-store changes are needed. `.state/certs/` is mounted read-only at `/certs`; `.state/pki/` holds private CA keys and is not mounted. The ingress root signs an intermediate, which signs the ingress server and trusted operator leaves. The workload and HTTPS-origin roots are separate trust anchors; the rogue root is never trusted by the proxies. A `NAME.pem` contains the leaf followed by its intermediate when applicable; the private key is `NAME.key`.

| Trust anchor | Files (leaf stems) | Certificate SANs |
| --- | --- | --- |
| `ingress-ca.pem` | `public`, `admin`, `wrong-server` | DNS `public.lab.test`, `admin.lab.test`, `wrong.lab.test`, respectively |
| `ingress-ca.pem` | `ingress-client`, `wrong-client` | URI `spiffe://lab.test/operator/admin`, `spiffe://lab.test/operator/reader`, respectively |
| `rogue-ca.pem` | `rogue-client` | URI `spiffe://lab.test/operator/admin` (correct identity string, wrong issuer) |
| `workload-ca.pem` | `app-a`, `app-b`, `app-c` | DNS `sidecar-a`, `sidecar-b`, `sidecar-c`; URI `spiffe://lab.test/workload/app-a`, `spiffe://lab.test/workload/app-b`, `spiffe://lab.test/workload/app-c`, respectively |
| `origin-ca.pem` | `tls-a`, `tls-b` | DNS `partner-a.test`, `partner-b.test`, respectively |

## Lab 5 — TLS ingress and downstream mTLS

**Role:** Ingress. **Goal:** Terminate TLS, select a server by SNI, and authenticate and authorize an administrative client.

### 1. Set up the lab

```sh
mkdir -p configs/lab5
sh fixtures/pki.sh
sh lab.sh up stable canary
```

`stable:8080` and `canary:8080` serve plaintext HTTP over Compose DNS. The primary Envoy's container port `8443` is published on host loopback; the probe uses curl's DNS override rather than changing system DNS.

### 2. Prepare your Envoy configuration

Author `configs/lab5/envoy.yaml`. On `0.0.0.0:8443`, inspect TLS ClientHello SNI and select distinct TLS chains for `public.lab.test` and `admin.lab.test`; reject connections without matching SNI. Both chains must negotiate TLS 1.2 and 1.3. Keep HTTP authority matching separate from SNI: each chain serves only its own hostname, including when the authority carries `:8443`.

- **Public:** Serve `public.lab.test` without a client certificate and forward HTTP to `stable:8080`. Load the `public-ingress` certificate secret from `/certs/public-sds.yaml` and poll it (about every two seconds) so rotation works even if the host bind mount misses filesystem events.
- **Admin:** Serve `admin.lab.test` using `/certs/admin.pem` and `/certs/admin.key`, and forward authorized requests to `canary:8080`. Require a client certificate anchored in `/certs/ingress-ca.pem` and the exact URI SAN `spiffe://lab.test/operator/admin`. A trusted issuer alone is insufficient.
- Log SNI, negotiated TLS version, local DNS SAN, peer URI SAN and serial, and HTTP result/details to stdout. TLS failures occur before HTTP logging; inspect TLS and filter-chain miss counters.

API references: [TLS inspector](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/listener/tls_inspector/v3/tls_inspector.proto), [listener and filter chains](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/listener/v3/listener_components.proto), [TLS contexts and SDS integration](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/transport_sockets/tls/v3/tls.proto), and [HTTP routes](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/route/v3/route.proto).

#### Check SNI, authority, and client authentication

```sh
sh lab.sh check configs/lab5/envoy.yaml
sh lab.sh run configs/lab5/envoy.yaml

ingress() {
  hostname=$1; shift
  curl --noproxy '*' -sS -i --max-time 5 --cacert .state/certs/ingress-ca.pem \
    --resolve "$hostname:8443:127.0.0.1" "$@" "https://$hostname:8443/echo/tls"
}

ingress public.lab.test                         # 200, stable
# TLS failure: absent client certificate
ingress admin.lab.test
# TLS failure: trusted client but wrong URI SAN
ingress admin.lab.test --cert .state/certs/wrong-client.pem --key .state/certs/wrong-client.key
# TLS failure: correct URI SAN, untrusted issuer
ingress admin.lab.test --cert .state/certs/rogue-client.pem --key .state/certs/rogue-client.key
# TLS failure: unknown SNI, no filter chain
ingress wrong.lab.test
# HTTP 404: TLS used the public chain; only HTTP Host was changed
ingress public.lab.test -H 'Host: admin.lab.test'
# 200, canary
ingress admin.lab.test --cert .state/certs/ingress-client.pem --key .state/certs/ingress-client.key

sh lab.sh admin '/stats?filter=ssl\.|no_filter_chain_match'
sh lab.sh compose logs --tail=30 envoy
```

Confirm both versions with the valid DNS name. Record the negotiated protocol, leaf DNS name, issuer chain, and successful verification. For a trusted-issuer but DNS-invalid server, temporarily use `/certs/wrong-server.pem` and `/certs/wrong-server.key` on the **admin** chain. Re-run `sh lab.sh run configs/lab5/envoy.yaml` and repeat the valid client request: curl must reject the certificate for `admin.lab.test`. Restore the admin pair and re-run the original config before proceeding. No test should need `--insecure`.

```sh
for version in -tls1_2 -tls1_3; do
  openssl s_client "$version" -connect 127.0.0.1:8443 -servername public.lab.test \
    -CAfile .state/certs/ingress-ca.pem -verify_hostname public.lab.test \
    -verify_return_error -showcerts </dev/null
done
```

#### Rotate the public identity without restarting

Rotate the public certificate without running or restarting Envoy. The helper issues a new key and leaf under new filenames and then atomically renames a complete SDS resource file over the old one. Do not single-file mount `public-sds.yaml` or separately overwrite a visible key and certificate. Run repeated, fresh requests while rotating, and compare the leaf serial and primary container start timestamp:

```sh
public_serial() {
  openssl s_client -connect 127.0.0.1:8443 -servername public.lab.test \
    -CAfile .state/certs/ingress-ca.pem -verify_hostname public.lab.test \
    -verify_return_error </dev/null 2>/dev/null | openssl x509 -noout -serial
}
envoy_instance() {
  docker inspect --format '{{.Id}} {{.State.StartedAt}}' "$(sh lab.sh compose ps -q envoy)"
}
old=$(public_serial)
instance=$(envoy_instance)
(
  i=0
  while [ "$i" -lt 25 ]; do
    curl --noproxy '*' -fsS --max-time 3 --cacert .state/certs/ingress-ca.pem \
      --resolve public.lab.test:8443:127.0.0.1 https://public.lab.test:8443/health >/dev/null || exit 1
    i=$((i + 1))
    sleep 1
  done
) &
probe=$!
sh fixtures/pki.sh rotate-public
wait "$probe" && echo 'All 25 HTTP probes succeeded'
new=$(public_serial)
printf 'Before: %s\nAfter:  %s\n' "$old" "$new"
test -n "$new" && test "$old" != "$new" && test "$instance" = "$(envoy_instance)"
sh lab.sh admin '/certs'
```

**Completion:** Show public and authorized admin success, distinguish each TLS rejection from the HTTP rejection, correlate the admin identity in logs, and show a serial change with no failed probes and an unchanged container instance. If a valid request fails immediately on startup, inspect `/certs` and the Envoy logs before re-running the config; on a failed live rotation verify that the SDS file references both readable files and inspect `/config_dump` for the active secret. Leave the rotated files in place while Envoy uses them.

**Interview drill:** Distinguish SNI, `Host`/`:authority`, certificate SAN, filter-chain matching, and HTTP route matching.

## Lab 6 — Explicit sidecar mesh

**Role:** Sidecar. **Goal:** Give workloads distinct identities, authorize the intended caller, and attribute failures to the right hop.

### 1. Set up the lab

```sh
mkdir -p configs/lab6
sh fixtures/pki.sh
```

`app-a`, `app-b`, and `app-c` each run the HTTP fixture on `127.0.0.1:8080` in the matching sidecar's network namespace. The three sidecars join the internal `mesh` network; the apps use their sidecar's interfaces. Keep these Compose service IDs: mesh DNS resolves `sidecar-b`, and the workload certificates use the sidecar IDs as DNS SANs and the app IDs in their workload URI SANs. Do not publish App B's ports. The apps cannot start until their corresponding sidecars exist; applying your configs in Part 2 starts the sidecars and makes their shared network available.

### 2. Prepare your Envoy configuration

Author `configs/lab6/sidecar-a.yaml`, `configs/lab6/sidecar-b.yaml`, and `configs/lab6/sidecar-c.yaml`:

| Sidecar | Listener | Upstream |
| --- | --- | --- |
| `sidecar-a` | `127.0.0.1:15001`, plaintext HTTP | `sidecar-b:15006`, mTLS client `app-a` |
| `sidecar-c` | `127.0.0.1:15001`, plaintext HTTP | `sidecar-b:15006`, mTLS client `app-c` |
| `sidecar-b` | `0.0.0.0:15006`, mTLS server `app-b` | `127.0.0.1:8080`, plaintext HTTP to its own app |

- A and C resolve B through Compose DNS and originate TLS with SNI `sidecar-b`, using their matching `/certs/app-a` or `/certs/app-c` PEM/key pair. Check both the workload CA (`/certs/workload-ca.pem`) and B's exact URI SAN `spiffe://lab.test/workload/app-b`. A and C should return a local HTTP 418 on `/outbound-local-error` without contacting B; forward other paths to B.
- B presents `/certs/app-b.pem` and `/certs/app-b.key` and requires a client certificate trusted by `/certs/workload-ca.pem`. Both A and C must pass TLS. Use HTTP RBAC before routing to authorize only the authenticated URI `spiffe://lab.test/workload/app-a`, never a caller-controlled header. The authenticated principal uses the URI SAN before the DNS SAN or subject. C must receive HTTP 403 rather than a TLS alert. Forward authorized requests to B's plaintext loopback backend.
- Preserve the incoming `x-request-id` and pass `traceparent` through unchanged; this tests propagation, not a tracing exporter. Log both headers, status/details/flags, upstream host, downstream and upstream TLS versions and peer URI SANs to stdout. Label each proxy's log distinctly.

API references: [TLS contexts](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/transport_sockets/tls/v3/tls.proto), [HTTP RBAC](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/http/rbac/v3/rbac.proto), [authenticated principals](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/rbac/v3/rbac.proto), and [HTTP connection manager](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/network/http_connection_manager/v3/http_connection_manager.proto).

#### Start the sidecars and apps, then trace the requests

```sh
sh lab.sh proxy sidecar-b configs/lab6/sidecar-b.yaml
sh lab.sh proxy sidecar-a configs/lab6/sidecar-a.yaml
sh lab.sh proxy sidecar-c configs/lab6/sidecar-c.yaml
sh lab.sh up app-a app-b app-c

mesh_request() {
  sh lab.sh compose exec -T "$1" python - "$2" <<'PY'
import http.client, sys, uuid
request = uuid.uuid4().hex
traceparent = f"00-{request}-{uuid.uuid4().hex[:16]}-01"
request_id = str(uuid.UUID(request))
conn = http.client.HTTPConnection("127.0.0.1", 15001, timeout=5)
conn.request("GET", sys.argv[1], headers={"x-request-id": request_id, "traceparent": traceparent})
response = conn.getresponse()
print(request_id, traceparent, response.status, response.read().decode())
PY
}

mesh_request app-a /from-app                # 200, app-b; both headers echoed
mesh_request app-c /from-app                # 403: B's RBAC, not a TLS alert
mesh_request app-a /outbound-local-error    # 418: A's local reply, no B log for this ID
sh lab.sh fault app-b status=503
mesh_request app-a /from-app                # 503: app-b response, via upstream at both proxies
sh lab.sh fault app-b clear
sh lab.sh compose logs --tail=40 sidecar-a sidecar-b sidecar-c
sh lab.sh admin '/stats?filter=rbac\.|ssl\.' sidecar-b
```

#### Check that B's backend is not directly reachable

Prove B's app listener is reachable only inside its network namespace. Separately from the proxied requests above, B should succeed locally but A should have no TCP listener at B's mesh IP on port 8080:

```sh
sh lab.sh compose exec -T app-b python -c \
  'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=3).status)'
sh lab.sh compose exec -T app-a python - <<'PY'
import socket
address = socket.gethostbyname("sidecar-b")
print("B mesh IP:", address)
try:
    with socket.create_connection((address, 8080), timeout=3):
        raise SystemExit("unexpected direct access to app-b")
except (ConnectionRefusedError, TimeoutError) as err:
    print("direct access blocked:", err)
PY
```

**Completion:** Correlate each request ID across the proxies it reached; verify the TLS peer identity in each direction and the preserved trace header at App B. Explain why C's authenticated request still got HTTP 403, and which component produced each error. If testing later labs, keep the sidecars available; restore any modified YAML with `sh lab.sh proxy SERVICE FILE` and clear App B's fault before moving on.

**Interview drill:** What is the difference between encrypted traffic, authenticating the peer, and authorizing it to call this workload?

## Lab 7 — Egress gateway and TLS origination

**Role:** Sidecar plus egress gateway. **Goal:** Restrict destinations, originate verified HTTPS, and prove direct connections from the workload are blocked in this topology.

### 1. Set up the lab

```sh
mkdir -p configs/lab7
sh lab.sh compose stop envoy
sh fixtures/pki.sh
sh lab.sh compose up -d --no-deps --scale tls-a=1 --scale tls-b=1 tls-a tls-b
```

Stop the primary Envoy so a different lab's ingress config cannot bridge networks. The fake origins listen on TCP 8443 on `outside` and the default network (also used in Lab 10), without published ports. `egress` joins `mesh` and `outside`; App A shares `sidecar-a`'s namespace and is only on the internal `mesh`. Start App A only after its sidecar is applied in Part 2. Keep the Compose service IDs: `egress`, `tls-a`, and `tls-b` are network-scoped DNS names; `partner-a.test` and `partner-b.test` are the HTTPS identities, not Compose service names. The origins require exact SNI and report it, the served protocol version, and a replica identifier in JSON. No requests go to the public Internet.

### 2. Prepare your Envoy configuration

Use the App A configuration you authored in [Lab 6](#lab-6--explicit-sidecar-mesh) as the starting point:

```sh
cp configs/lab6/sidecar-a.yaml configs/lab7/sidecar-a.yaml
```

- Extend `configs/lab7/sidecar-a.yaml` with a plaintext HTTP listener on `127.0.0.1:15002`. Forward ordinary HTTP to `egress:15008` over plaintext using Compose DNS, preserving the original authority.
- Author `configs/lab7/egress.yaml` to accept plaintext HTTP on `0.0.0.0:15008`. Only the exact authorities `partner-a.test` and `partner-b.test` may select an upstream. Deny other authorities with a local 403. Neither listener may allow CONNECT, even for an allowlisted target; no tunneling or dynamic forward proxy.
- Use one fixed cluster per destination: name them `partner_a` and `partner_b` for the probes. Resolve `tls-a:8443` and `tls-b:8443`, respectively, using IPv4 strict DNS with a fixed refresh around two seconds instead of the DNS TTL. Originate verified HTTPS using HTTP/1.1: send the matching `partner-*.test` SNI and require both `/certs/origin-ca.pem` trust and an exact DNS SAN for the same name. The DNS address determines where to connect; SNI and certificate validation govern the server's identity.
- Log authority, **upstream** SNI, upstream address, peer DNS SAN, negotiated upstream TLS version, HTTP result details/flags, upstream transport failure reason, and bytes received/sent. Keep local denials distinguishable from attempted upstream connections.

API references: [cluster discovery and upstreams](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/cluster/v3/cluster.proto), [HTTP virtual hosts and routes](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/route/v3/route_components.proto), [upstream TLS](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/transport_sockets/tls/v3/tls.proto), and [certificate validation](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/transport_sockets/tls/v3/common.proto).

#### Start the gateway and sidecar, then test the allowlist

```sh
sh lab.sh proxy egress configs/lab7/egress.yaml
sh lab.sh proxy sidecar-a configs/lab7/sidecar-a.yaml
sh lab.sh up app-a

egress_request() {
  sh lab.sh compose exec -T app-a python - "$1" <<'PY'
import http.client, sys
conn = http.client.HTTPConnection("127.0.0.1", 15002, timeout=5)
conn.request("GET", "/origin-check", headers={"Host": sys.argv[1]})
response = conn.getresponse()
print(response.status, response.read().decode())
PY
}

egress_request partner-a.test    # 200: tls-a with SNI partner-a.test and TLS version
egress_request partner-b.test    # 200: tls-b with SNI partner-b.test and TLS version
egress_request partner-c.test    # 403: no upstream attempt
egress_request tls-a             # 403: Compose DNS name is not an allowed HTTP authority

sh lab.sh compose exec -T app-a python - <<'PY'
import http.client
# Both listeners must reject CONNECT, even for an allowlisted HTTPS name.
for host, port in [("127.0.0.1", 15002), ("egress", 15008)]:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    conn.request("CONNECT", "partner-a.test:443", headers={"Host": "partner-a.test:443"})
    response = conn.getresponse()
    print(host, response.status)
    assert response.status == 403
    conn.close()
PY
sh lab.sh compose logs --tail=40 egress
```

#### Separate SNI rejection from SAN rejection

For one request, change **only** `partner_a`'s SNI to `partner-b.test`; reapply via `sh lab.sh proxy egress configs/lab7/egress.yaml`. Expect HTTP 503 with an upstream connection/transport failure in egress logs. `sh lab.sh compose logs --tail=20 tls-a` shows the origin's explicit SNI rejection. Restore SNI, then change **only** the expected DNS SAN to `partner-b.test` and reapply. This time the origin accepts SNI but Envoy rejects the server identity. Expect 503 again; inspect `sh lab.sh admin '/stats?filter=cluster.partner_a.ssl' egress` for `fail_verify_san`. The two failures are distinct. Restore both settings and reapply before the DNS exercise.

#### Probe direct connections from App A

With one replica of each origin, probe both by DNS and by each of their actual IPs directly from the app namespace. A DNS failure alone is not proof of TCP isolation. Neither origin should be accessible from App A, even though both proxied requests succeeded:

```sh
origin_ips=$(
  for service in tls-a tls-b; do
    docker inspect --format '{{range .NetworkSettings.Networks}}{{println .IPAddress}}{{end}}' \
      "$(sh lab.sh compose ps -q "$service")"
  done
)
# Intentional word splitting: one argument per IP.
sh lab.sh compose exec -T app-a python - $origin_ips <<'PY'
import socket, sys
assert len(sys.argv[1:]) == 4, "expected two IPs per origin; check that each has one replica"
for target in ["tls-a", "tls-b", *sys.argv[1:]]:
    try:
        with socket.create_connection((target, 8443), timeout=2):
            raise SystemExit(f"unexpected direct access to {target}")
    except OSError as err:
        print(target, "blocked:", err)
PY
```

#### Observe DNS membership changes live

Use DNS endpoint addition/removal as a reproducible update rather than assuming a restarted container gets a new IP. Capture one address initially, then scale to two without reloading either proxy. The commands wait for each membership change. Compare the returned `instance` fields while two replicas are up, and verify that the removed address disappears after scaling back down.

```sh
await_partner_count() {
  attempts=0
  while [ "$attempts" -lt 15 ]; do
    if sh lab.sh admin '/clusters?format=json' egress | jq -er --argjson count "$1" '
      .cluster_statuses[] | select(.name == "partner_a")
      | [.host_statuses[].address.socket_address.address] | select(length == $count)[]'; then
      return 0
    fi
    attempts=$((attempts + 1))
    sleep 2
  done
  printf 'Did not observe %s DNS endpoints\n' "$1" >&2
  return 1
}
await_partner_count 1
sh lab.sh compose up -d --no-deps --scale tls-a=2 tls-a
await_partner_count 2
for i in 1 2 3 4; do egress_request partner-a.test; done
sh lab.sh compose up -d --no-deps --scale tls-a=1 tls-a
await_partner_count 1
```

**Completion:** Show allowed HTTPS, a local denial for an unknown destination and CONNECT, distinct evidence for bad SNI versus bad SAN, DNS membership change without an Envoy reload, and direct connection failures from the workload. This demonstrates network separation for the tested sockets, not a general Internet or Docker-host security boundary. A privileged Docker user can reconnect networks, and another correctly configured dual-homed proxy could provide another path. The egress gateway, not the sidecar, owns the host allowlist; mesh workloads can reach it directly in this lab. Restore the known-good egress config and one `tls-a` replica; reapply Lab 6's A config if you want to remove the egress listener.

**Interview drill:** Why does allowing arbitrary dynamic proxy destinations defeat an egress boundary? What would you have to control in addition to the hostname?

## Lab 10 — L4 TCP proxy and TLS passthrough

**Role:** Ingress. **Goal:** Observe raw TCP, SNI-based TLS passthrough, and connection-level failures without HTTP termination at the proxy.

### 1. Set up the lab

```sh
mkdir -p configs/lab10
sh fixtures/pki.sh
sh lab.sh up stable tcp-echo
sh lab.sh compose up -d --no-deps --scale tls-a=1 --scale tls-b=1 tls-a tls-b
```

On the default Compose network, `tcp-echo:9000` echoes raw bytes and `tcp-echo:9001` requires a PROXY protocol v1 header before echoing. The two origin fixtures listen on `tls-a:8443` and `tls-b:8443`, with certificates for `partner-a.test` and `partner-b.test`, respectively. The `stable` container can reach the primary proxy as `envoy` on this network; the host reaches its published TLS port on loopback. Keep those service IDs for Compose DNS and the expected TLS names for SNI and host verification.

### 2. Prepare your Envoy configuration

Author `configs/lab10/envoy.yaml`. Use TCP proxying to fixed destinations discovered through Compose DNS, with distinct TCP stats prefixes per forwarding path:

| Primary listener | Required behavior |
| --- | --- |
| `0.0.0.0:10000` | Forward arbitrary bytes to `tcp-echo:9000`, using stats prefix `echo` and closing idle connections after three seconds. |
| `0.0.0.0:8443` | Inspect ClientHello and forward TLS unchanged: `partner-a.test` to `tls-a:8443`, `partner-b.test` to `tls-b:8443`; reject missing or unknown SNI. |

Envoy must neither terminate nor originate TLS on the passthrough path: the origins present their own certificates and negotiate TLS with the client. Log inspected SNI, downstream address, upstream endpoint, flags, connection termination details, byte counts, and duration to stdout. Filter-chain misses occur before the TCP proxy runs, so check the listener's `no_filter_chain_match` counter rather than expecting a TCP access log for those misses.

API references: [TCP proxy](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/network/tcp_proxy/v3/tcp_proxy.proto), [TLS inspector](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/listener/tls_inspector/v3/tls_inspector.proto), and [listener and filter chains](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/listener/v3/listener_components.proto).

#### Verify raw echo, idle close, and TLS passthrough

```sh
sh lab.sh check configs/lab10/envoy.yaml
sh lab.sh run configs/lab10/envoy.yaml

# Send binary-safe payload and confirm Envoy closes the idle socket after about 3 s.
sh lab.sh compose exec -T stable python - <<'PY'
import socket, time
with socket.create_connection(("envoy", 10000), timeout=5) as conn:
    print("client socket:", conn.getsockname())
    payload = b"echo\x00lab\n"
    conn.sendall(payload)
    with conn.makefile("rb") as reader:
        assert reader.read(len(payload)) == payload
    started = time.monotonic()
    assert conn.recv(1) == b"", "expected the idle connection to close"
    print(f"idle connection closed after {time.monotonic() - started:.1f}s")
PY

for name in partner-a.test partner-b.test; do
  curl --noproxy '*' -fsS --max-time 5 --cacert .state/certs/origin-ca.pem \
    --resolve "$name:8443:127.0.0.1" "https://$name:8443/through-tcp"
done
# Should fail before any peer certificate is available (no SNI or no matching SNI).
openssl s_client -connect 127.0.0.1:8443 -noservername </dev/null
openssl s_client -connect 127.0.0.1:8443 -servername unknown.test </dev/null
sh lab.sh admin '/stats?filter=tcp\.|no_filter_chain_match|tls_inspector'
sh lab.sh compose logs --tail=30 envoy tcp-echo
```

The two curl calls must return distinct origin names. To prove certificate ownership, extract each served leaf's fingerprint (showing A below), compare it to the fixture certificate, and explain why the Lab 5 listener did not work this way. In the logs for passthrough, SNI comes from inspection; Envoy did not negotiate the origin's TLS version or parse the HTTP path. In the stats, look for `tcp.echo.idle_timeout` and verify the no-SNI/unknown-SNI attempts increment `listener.*.no_filter_chain_match`.

```sh
openssl s_client -connect 127.0.0.1:8443 -servername partner-a.test \
  -CAfile .state/certs/origin-ca.pem -verify_hostname partner-a.test \
  -verify_return_error </dev/null 2>/dev/null | openssl x509 -noout -sha256 -fingerprint
openssl x509 -in .state/certs/tls-a.pem -noout -sha256 -fingerprint
```

#### Optional — original client address with PROXY protocol

In the raw echo test, `tcp-echo:9000` logs `peer` as Envoy's upstream socket, not the address printed by the `stable` client. Change the raw echo upstream to `tcp-echo:9001`, reapply with `sh lab.sh run configs/lab10/envoy.yaml`, and repeat the probe without PROXY protocol enabled. The fixture closes the socket and logs a rejected header instead of returning the payload.

Make Envoy send a [PROXY protocol v1 header on the upstream connection](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/transport_sockets/proxy_protocol/v3/upstream_proxy_protocol.proto) for that echo cluster only, leaving the following payload as raw bytes. Reapply the config and repeat the raw echo probe. `peer` is still Envoy; `advertised_client` should now match the IP and port printed by `stable` and Envoy's downstream address. Use the same-bridge probe rather than the host port so host NAT does not obscure the comparison. The receiver should only trust PROXY protocol headers from trusted proxies; do not enable a downstream decoder for arbitrary clients.

**Completion:** Demonstrate echo, idle close, deliberate no-SNI failure, and both passthrough origins with their own certificates; support each outcome with the connection metrics or logs. If a chain is wrong, compare `/config_dump` and `no_filter_chain_match` before changing certificates. After the optional drill, restore raw port 9000 and remove the wrapper to return to the baseline. Use `sh lab.sh compose stop tcp-echo tls-a tls-b` when done with these fixtures, or keep the origins for the capstone.

**Interview drill:** Why can Envoy route passthrough TLS by SNI but not by HTTP path?
