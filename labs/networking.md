# Networking labs: TLS, sidecars, egress, and TCP

Run commands from the repository root with Docker Compose, a PEM-capable `curl`, `jq`, and OpenSSL 3 (`openssl version`; use an OpenSSL 3 installation if the system command lacks the client flags below). Python probes run inside the provided containers. Envoy runs v1.40.2; write your own v3 YAML. Save the configs below in `.state/labs/` and keep admin bound to `127.0.0.1:9901` inside each Envoy. In each HTTP connection manager (`envoy.filters.network.http_connection_manager`, `envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager`), use `envoy.filters.http.router` (`envoy.extensions.filters.http.router.v3.Router`) as the final HTTP filter. Aim for a `connect_timeout` of `1s` in these local clusters. Labs 5 and 10 replace the primary Envoy config; Lab 7 extends the App A configuration from Lab 6.

```sh
mkdir -p .state/labs
sh fixtures/pki.sh
```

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

Start `sh lab.sh up stable canary`. In `.state/labs/lab5.yaml`, make one listener on `0.0.0.0:8443`. Add the listener filter `envoy.filters.listener.tls_inspector` (`envoy.extensions.filters.listener.tls_inspector.v3.TlsInspector`). Create two filter chains with `filter_chain_match.transport_protocol: tls` and exactly one entry in `server_names` each (`public.lab.test` and `admin.lab.test`). Do not configure a default chain. Each chain uses transport socket `envoy.transport_sockets.tls` with `envoy.extensions.transport_sockets.tls.v3.DownstreamTlsContext`. Set `common_tls_context.tls_params.tls_minimum_protocol_version: TLSv1_2` and `tls_maximum_protocol_version: TLSv1_3` in both chains.

- **Public chain:** Use `common_tls_context.tls_certificate_sds_secret_configs` with secret name `public-ingress`. Its `sds_config.path_config_source.path` is `/certs/public-sds.yaml`; set `poll_interval: 2s` under `path_config_source` so host bind mounts that miss filesystem events still reload. Use only a `public.lab.test` HTTP vhost routing prefix `/` to `stable:8080` over plaintext.
- **Admin chain:** Use `common_tls_context.tls_certificates` with `certificate_chain.filename: /certs/admin.pem` and `private_key.filename: /certs/admin.key`. Set `require_client_certificate: true` in `DownstreamTlsContext`, then set `common_tls_context.validation_context.trusted_ca.filename: /certs/ingress-ca.pem`. Add `match_typed_subject_alt_names` with `san_type: URI` and `matcher.exact: spiffe://lab.test/operator/admin`. Use only an `admin.lab.test` HTTP vhost routing prefix `/` to `canary:8080` over plaintext.
- Set `ignore_port_in_host_matching: true` on each `RouteConfiguration` so curl's `:8443` authority suffix does not change virtual-host selection. Do not route an admin HTTP authority from the public chain. Set HCM stdout logs with `%REQUESTED_SERVER_NAME%`, `%DOWNSTREAM_TLS_VERSION%`, `%DOWNSTREAM_LOCAL_DNS_SAN%`, `%DOWNSTREAM_PEER_URI_SAN%`, `%DOWNSTREAM_PEER_SERIAL%`, `%RESPONSE_CODE%`, and `%RESPONSE_CODE_DETAILS%`. Handshake failures precede HTTP logging; check the listener TLS counters and `no_filter_chain_match` for those failures.

```sh
sh lab.sh check .state/labs/lab5.yaml
sh lab.sh run .state/labs/lab5.yaml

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

Confirm both versions with the valid DNS name. Record the negotiated protocol, leaf DNS name, issuer chain, and successful verification. For a trusted-issuer but DNS-invalid server, temporarily point the **admin** chain's `certificate_chain` and `private_key` at `/certs/wrong-server.pem` and `/certs/wrong-server.key`. Re-run `sh lab.sh run .state/labs/lab5.yaml` and repeat the valid client request: curl must reject the certificate for `admin.lab.test`. Restore the admin pair and re-run the original config before proceeding. No test should need `--insecure`.

```sh
for version in -tls1_2 -tls1_3; do
  openssl s_client "$version" -connect 127.0.0.1:8443 -servername public.lab.test \
    -CAfile .state/certs/ingress-ca.pem -verify_hostname public.lab.test \
    -verify_return_error -showcerts </dev/null
done
```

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

`app-a`, `app-b`, and `app-c` each run the HTTP fixture on `127.0.0.1:8080` in the matching sidecar's network namespace. Only the sidecars join the internal `mesh` network; the apps use their sidecar's interfaces. Do not publish App B's ports. Create `.state/labs/lab6-a.yaml`, `lab6-b.yaml`, and `lab6-c.yaml` in the same directory:

| Sidecar | Listener | Upstream |
| --- | --- | --- |
| `sidecar-a` | `127.0.0.1:15001`, plaintext HTTP | `sidecar-b:15006`, mTLS client `app-a` |
| `sidecar-c` | `127.0.0.1:15001`, plaintext HTTP | `sidecar-b:15006`, mTLS client `app-c` |
| `sidecar-b` | `0.0.0.0:15006`, mTLS server `app-b` | `127.0.0.1:8080`, plaintext HTTP to its own app |

- On A and C, resolve `sidecar-b` with a `STRICT_DNS` cluster. Configure `envoy.transport_sockets.tls` with `envoy.extensions.transport_sockets.tls.v3.UpstreamTlsContext`, `sni: sidecar-b`, the matching leaf/key under `/certs`, `trusted_ca.filename: /certs/workload-ca.pem`, and `match_typed_subject_alt_names` with `san_type: URI` and exact matcher `spiffe://lab.test/workload/app-b`. Use a plaintext `STATIC` cluster for B's loopback app. On A and C route `/outbound-local-error` to a `direct_response.status: 418` before the `/` route to B.
- On B, use `DownstreamTlsContext` with `/certs/app-b.pem`, `/certs/app-b.key`, `require_client_certificate: true` and `common_tls_context.validation_context.trusted_ca.filename: /certs/workload-ca.pem`. Both A and C should authenticate at TLS. Install `envoy.filters.http.rbac` (`envoy.extensions.filters.http.rbac.v3.RBAC`) before the router. Under `rules`, set `action: ALLOW` with a single policy, `permissions: [{any: true}]`, and `principals[].authenticated.principal_name.exact: spiffe://lab.test/workload/app-a`. The certificate has a URI SAN, which the authenticated principal uses before DNS SAN or subject. Do not use a client-supplied header as identity. C should reach the HTTP filter and get 403, not fail the TLS handshake.
- Preserve the incoming `x-request-id` (`preserve_external_request_id: true` on the HCMs), and pass `traceparent` through unchanged; this tests propagation, not a tracing exporter. Log `%REQUEST_HEADER(X-REQUEST-ID)%`, `%REQUEST_HEADER(TRACEPARENT)%`, `%RESPONSE_CODE%`, `%RESPONSE_CODE_DETAILS%`, `%RESPONSE_FLAGS%`, `%UPSTREAM_HOST%`, `%UPSTREAM_TLS_VERSION%`, `%UPSTREAM_PEER_URI_SAN%`, `%DOWNSTREAM_TLS_VERSION%`, and `%DOWNSTREAM_PEER_URI_SAN%` on stdout. Include a distinct proxy or listener label per log.

```sh
sh lab.sh proxy sidecar-b .state/labs/lab6-b.yaml
sh lab.sh proxy sidecar-a .state/labs/lab6-a.yaml
sh lab.sh proxy sidecar-c .state/labs/lab6-c.yaml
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

Stop the primary Envoy for this exercise (`sh lab.sh compose stop envoy`) so a different lab's ingress config cannot bridge networks. Run `sh fixtures/pki.sh` if needed and `sh lab.sh up tls-a tls-b`. The fake origins listen on TCP 8443 on `outside` and the default network, without published ports; the default network is used later by Lab 10. `egress` joins `mesh` and `outside`. App A and its sidecar are only on the internal `mesh`. The two origin containers require the exact TLS SNI and report it, the served protocol version, and a replica identifier in JSON. No requests go to the public Internet.

1. Copy `.state/labs/lab6-a.yaml` to `.state/labs/lab7-a.yaml` and add a new plaintext outbound HCM listener on `127.0.0.1:15002`. Forward HTTP prefix `/` to an `egress:15008` `STRICT_DNS` cluster over plaintext, preserving `Host`/`:authority`. Do not enable HTTP CONNECT upgrades.
2. In `.state/labs/lab7-egress.yaml`, listen for plaintext HTTP at `0.0.0.0:15008`. Use exact virtual-host domains `partner-a.test` and `partner-b.test`, each with a `/` route to its fixed cluster. Give the fallback `domains: ["*"]` a `/` route with `direct_response.status: 403`; do not forward arbitrary domains or IPs. Separate the policies: accept plaintext application HTTP only for the allowlist, originate HTTPS only to those two clusters, and deny CONNECT (leave `upgrade_configs` for CONNECT absent, including at the routes). Do not use a tunnel or dynamic forward proxy.
3. Set `type: STRICT_DNS`, `dns_lookup_family: V4_ONLY`, `dns_refresh_rate: 2s`, and `respect_dns_ttl: false` on `partner_a` and `partner_b`. In their `load_assignment`, resolve Compose DNS names `tls-a:8443` and `tls-b:8443`. In each upstream `envoy.transport_sockets.tls` / `UpstreamTlsContext`, set `sni` to the corresponding `partner-*.test`, `common_tls_context.validation_context.trusted_ca.filename: /certs/origin-ca.pem`, and an exact `match_typed_subject_alt_names` (type `DNS`) for the same `partner-*.test`. The Compose DNS target controls where to connect; it is not the hostname to authenticate. Use HTTP/1.1 upstream (the default if you do not request HTTP/2).
4. Log `%REQUEST_HEADER(:AUTHORITY)%`, `%UPSTREAM_SERVER_NAME%` (the upstream SNI, not the downstream `%REQUESTED_SERVER_NAME%`), `%UPSTREAM_HOST%`, `%UPSTREAM_PEER_DNS_SAN%`, `%UPSTREAM_TLS_VERSION%`, `%RESPONSE_CODE_DETAILS%`, `%RESPONSE_FLAGS%`, `%UPSTREAM_TRANSPORT_FAILURE_REASON%`, `%BYTES_RECEIVED%`, and `%BYTES_SENT%` on the egress HCM.

```sh
sh lab.sh proxy egress .state/labs/lab7-egress.yaml
sh lab.sh proxy sidecar-a .state/labs/lab7-a.yaml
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

For one request, change **only** `partner_a`'s SNI to `partner-b.test`; reapply via `sh lab.sh proxy egress .state/labs/lab7-egress.yaml`. Expect HTTP 503 with an upstream connection/transport failure in egress logs. `sh lab.sh compose logs --tail=20 tls-a` shows the origin's explicit SNI rejection. Restore SNI, then change **only** the exact SAN matcher to `partner-b.test` and reapply. This time the origin accepts SNI but Envoy rejects the server identity. Expect 503 again; inspect `sh lab.sh admin '/stats?filter=cluster.partner_a.ssl' egress` for `fail_verify_san`. The two failures are distinct. Restore both fields and reapply before the DNS exercise.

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

Run `sh fixtures/pki.sh` and `sh lab.sh up stable tcp-echo tls-a tls-b`. Author `.state/labs/lab10.yaml` with both listeners below. If you did Lab 7, make sure `tls-a` is back to one replica. Use `STRICT_DNS` clusters for Compose service endpoints and the network filter `envoy.filters.network.tcp_proxy` with type `envoy.extensions.filters.network.tcp_proxy.v3.TcpProxy`. Give each filter a distinct `stat_prefix` and fixed `cluster`.

| Primary listener | Match and cluster |
| --- | --- |
| `0.0.0.0:10000` | One unconditional raw chain to `tcp-echo:9000`, stat prefix `echo`, `idle_timeout: 3s` |
| `0.0.0.0:8443` | Use `envoy.filters.listener.tls_inspector`; two chains with `transport_protocol: tls` and `server_names` containing only `partner-a.test` or `partner-b.test`. Send to `tls-a:8443` or `tls-b:8443`, respectively. No default chain. |

Use neither a downstream TLS transport socket nor an upstream TLS transport socket on the passthrough path: `tls_inspector` reads the ClientHello and leaves the bytes for `tcp_proxy`. The origins, not Envoy, present their certificate and terminate TLS. Set stdout TCP `access_log` with `%REQUESTED_SERVER_NAME%`, `%DOWNSTREAM_REMOTE_ADDRESS%`, `%UPSTREAM_HOST%`, `%RESPONSE_FLAGS%`, `%CONNECTION_TERMINATION_DETAILS%`, `%BYTES_RECEIVED%`, `%BYTES_SENT%`, and `%DURATION%`. No-match cases occur before a TCP filter runs; use listener-level `no_filter_chain_match` instead of expecting a TCP filter log for those rejected connections.

```sh
sh lab.sh check .state/labs/lab10.yaml
sh lab.sh run .state/labs/lab10.yaml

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

### Optional — original client address with PROXY protocol

In the raw echo test, `tcp-echo:9000` logs `peer` as Envoy's upstream socket, not the address printed by the `stable` client. Change the raw echo upstream to `tcp-echo:9001`, reapply with `sh lab.sh run .state/labs/lab10.yaml`, and repeat the probe without PROXY protocol enabled. The fixture closes the socket and logs a rejected header instead of returning the payload.

Wrap only that upstream cluster's raw socket with `envoy.transport_sockets.upstream_proxy_protocol`, typed `envoy.extensions.transport_sockets.proxy_protocol.v3.ProxyProtocolUpstreamTransport`. Set `config.version: V1` and its nested `transport_socket` to `envoy.transport_sockets.raw_buffer` with `envoy.extensions.transport_sockets.raw_buffer.v3.RawBuffer`. Reapply the config and repeat the raw echo probe. `peer` is still Envoy; `advertised_client` should now match the IP and port printed by `stable` and Envoy's downstream address. Use the same-bridge probe rather than the host port so host NAT does not obscure the comparison. The receiver should only trust PROXY protocol headers from trusted proxies; do not enable a downstream decoder for arbitrary clients.

**Completion:** Demonstrate echo, idle close, deliberate no-SNI failure, and both passthrough origins with their own certificates; support each outcome with the connection metrics or logs. If a chain is wrong, compare `/config_dump` and `no_filter_chain_match` before changing certificates. After the optional drill, restore raw port 9000 and remove the wrapper to return to the baseline. Use `sh lab.sh compose stop tcp-echo tls-a tls-b` when done with these fixtures, or keep the origins for the capstone.

**Interview drill:** Why can Envoy route passthrough TLS by SNI but not by HTTP path?
