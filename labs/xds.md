# Lab 12 — xDS dynamic configuration

**Role:** Control plane · **Goal:** Update routes and endpoints without restarting Envoy, and distinguish transport, validation, warming, and traffic failures.

## 1. Set up the lab

Run the commands from the repository root with Docker Compose v2, `curl`, and `jq` (1.6 or later) in a POSIX-style shell. The runner uses Envoy v1.40.2. Keep the variables and functions in the same terminal unless instructed otherwise.

```sh
sh lab.sh up stable canary xds
sh lab.sh fault stable clear
sh lab.sh fault canary clear
S=configs/lab12
W=.state/xds/lab12
HTTP=http://127.0.0.1:8080/lab12
P=http://127.0.0.1:18001
PUB=$P/snapshot/lab12
mkdir -p "$S" "$W"

curl -fsS http://127.0.0.1:18081/lab12 | jq -er .service  # stable
curl -fsS http://127.0.0.1:18082/lab12 | jq -er .service  # canary
curl -fsS "$P/health"

resolve() {
  sh lab.sh compose exec -T stable python -c \
    'import socket, sys; print(socket.gethostbyname(sys.argv[1]))' "$1"
}
stable_ip=$(resolve stable)
canary_ip=$(resolve canary)
```

The EDS assignments use literal **container** IPs on port `8080`: the host ports above are for direct probes, and a bare EDS socket address does not resolve a Docker DNS name. Resolve the addresses again and republish if a backend container is replaced. Envoy reaches the publisher's ADS service at `xds:18000` inside Compose; the host port `18001` is the HTTP publication and event API, not gRPC.

## 2. Prepare your Envoy configuration

Author the bootstraps and JSON templates in `configs/lab12/`. Use `@stable@` and `@canary@` as the exact string values of endpoint `socket_address.address` in your templates. Only rendered publications go in `.state/xds/lab12/`, mounted as `/xds/lab12` in Envoy. Commit the source templates, not the resolved IPs. For filesystem SDS and certificate rotation, see Lab 5 in [Networking labs](networking.md).

### Load a resource graph from files

Create `envoy.yaml` with the admin listener at `127.0.0.1:9901`, a v3 filesystem source for LDS and CDS, and no static listeners or clusters. Use a [path config source](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/core/v3/config_source.proto.html) with a short poll interval (e.g. `1s`) for all four discovery types, including the sources in the resources below. Polling makes updates portable across Docker bind mounts; replace files atomically, not in place.

Each JSON file is a v3 [DiscoveryResponse](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/service/discovery/v3/discovery.proto.html) with a `version_info`, a `type_url`, and a `resources` array. Use the `type.googleapis.com/` prefix with the fully qualified resource type, and include each resource's `@type` tag in that array. The source filenames in this table also name their rendered files under `/xds/lab12/`.

| Source file | v3 resource | Interface and behavior |
|---|---|---|
| `lds.json` | [`envoy.config.listener.v3.Listener`](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/listener/v3/listener.proto.html) | `lab12_http` accepts HTTP at `0.0.0.0:8080`. Use an [HTTP connection manager](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/filters/network/http_connection_manager/v3/http_connection_manager.proto.html) with a terminal router filter and RDS for `lab12_routes` from `rds.json`. For the failure probes below, send response code, response-code details, response flags, and upstream cluster to stdout using an [access log](https://www.envoyproxy.io/docs/envoy/v1.40.2/configuration/observability/access_log/usage). |
| `rds.json` | [`envoy.config.route.v3.RouteConfiguration`](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/route/v3/route.proto.html) | `lab12_routes` accepts any host and initially routes all paths (including `/lab12`) to `stable_pool`. Set the missing-cluster response to `503` and leave `validate_clusters` disabled in the baseline so an accepted route can outlive its target. See the [route action API](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/route/v3/route_components.proto.html#envoy-v3-api-msg-config-route-v3-routeaction). |
| `cds.json` | [`envoy.config.cluster.v3.Cluster`](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/cluster/v3/cluster.proto.html) | `stable_pool` and `canary_pool` are EDS-backed clusters with round-robin balancing. Each subscribes to its own file below. Do not override the EDS service name. |
| `eds-stable.json`, `eds-canary.json` | [`envoy.config.endpoint.v3.ClusterLoadAssignment`](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/endpoint/v3/endpoint.proto.html) | One assignment per file; its `cluster_name` matches the subscribing cluster. Start with one healthy endpoint per assignment, using its backend's placeholder. Filesystem discovery does not filter a shared EDS response by subscribed name, so do not put both assignments in a single file. |

Render your templates and start Envoy. `run` validates the bootstrap before installing it; check the proxy's runtime state to validate acceptance of dynamic resources.

```sh
render_eds() {
  jq -e --arg stable "$stable_ip" --arg canary "$canary_ip" \
    -f fixtures/xds/render-eds.jq "$1"
}
publish_file() {
  render_eds "$S/$1" > "$W/$2.next" && mv "$W/$2.next" "$W/$2"
}
canary_members() {
  sh lab.sh admin '/stats?filter=^cluster[.]canary_pool[.]membership_total$'
}
publish_file lds.json lds.json &&
  publish_file cds.json cds.json &&
  publish_file rds.json rds.json &&
  publish_file eds-stable.json eds-stable.json &&
  publish_file eds-canary.json eds-canary.json &&
  sh lab.sh run "$S/envoy.yaml"
curl -fsS "$HTTP" | jq -er .service  # stable
sh lab.sh admin '/config_dump?include_eds' | jq -r '.configs[]."@type"'
sh lab.sh admin /server_info | jq .uptime_current_epoch
```

#### Update routes and endpoints without restarting

Author `rds-canary-fs.json` to select `canary_pool`; publish it to the original RDS path. Author `eds-canary-mixed-fs.json` to add the stable backend to the **canary** assignment (not to add a second assignment). Give each changed envelope a fresh `version_info`. Run each update separately and wait for the next poll before checking traffic.

```sh
publish_file rds-canary-fs.json rds.json
curl -fsS "$HTTP" | jq -er .service  # canary

publish_file eds-canary-mixed-fs.json eds-canary.json
canary_members                      # 2
for i in 1 2 3 4 5 6; do curl -fsS "$HTTP" | jq -er .service; done
```

Both backends should answer during sampling. Give the original single-endpoint `eds-canary.json` a fresh version and republish it with `publish_file eds-canary.json eds-canary.json`. Confirm member count `1` and canary-only traffic. Then author `rds-invalid-fs.json` from the last good route table, but give its virtual host an empty `domains` list and assign a new version. Publish it and compare the rejected update with the still-serving canary route:

```sh
publish_file rds-invalid-fs.json rds.json
# After the next poll:
curl -fsS "$HTTP" | jq -er .service
sh lab.sh admin '/stats?filter=update_(rejected%7Cfailure)'
sh lab.sh compose logs --tail=20 envoy
sh lab.sh admin /server_info | jq .uptime_current_epoch
```

Give `rds-canary-fs.json` a fresh version and restore it with `publish_file rds-canary-fs.json rds.json`. Filesystem discovery has no remote ACK/NACK: use Envoy's state, logs, counters, and traffic. The uptime should keep increasing throughout these updates.

### Move the same graph to SotW ADS

Create `envoy-ads.yaml` and `snapshot.json` in `configs/lab12/`. Keep the same admin address and resource names but switch **all** discovery subscriptions, including the RDS and EDS subscriptions inside their parent resources, to v3 ADS. Set the bootstrap node ID to `lab12`, matching the publisher URL. Start with `GRPC` (state of the world, or SotW) in the [ADS bootstrap](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/config/bootstrap/v3/bootstrap.proto.html#envoy-v3-api-msg-config-bootstrap-v3-bootstrap-dynamicresources).

Configure the Envoy gRPC client to reach `xds:18000` using a static management cluster (e.g. `xds_control`), Docker DNS, and plaintext [HTTP/2 upstream protocol options](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/extensions/upstreams/http/v3/http_protocol_options.proto.html). Keep that cluster static so a discovery outage cannot remove the connection needed to obtain discovery resources.

In `snapshot.json`, supply the original stable route and both EDS clusters/assignments using the [publisher contract below](#publish-your-capstone-resources). The same resource objects now go in the `lds`, `rds`, `cds`, and `eds` lists, without the filesystem `DiscoveryResponse` envelopes. Keep address placeholders and omit `version` in the lab's snapshots so each PUT returns a fresh fixture-assigned version.

```sh
put_snapshot() {
  curl -fsS -X PUT -H 'Content-Type: application/json' --data-binary "@$1" "$PUB" |
    jq -er .version
}
publish() {
  render_eds "$S/$1" > "$W/snapshot.json" && put_snapshot "$W/snapshot.json"
}
publish_baseline() {
  render_eds "$S/snapshot.json" |
    jq -e --arg kind "$1" '{($kind): .[$kind]}' > "$W/snapshot.json" &&
    put_snapshot "$W/snapshot.json"
}
events() { curl -fsS "$P/events"; }
await_xds() {
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if events | jq -e --arg event "$1" --arg kind "$2" --arg version "$3" \
      'any(.[]; .node == "lab12" and .event == $event and .type == $kind
        and .response_version == $version)' >/dev/null; then
      return 0
    fi
    sleep 1
  done
  printf 'No %s for %s version %s; inspect /events and Envoy logs.\n' "$1" "$2" "$3" >&2
  return 1
}

baseline=$(publish snapshot.json) && sh lab.sh run "$S/envoy-ads.yaml"
await_xds ack rds "$baseline"
curl -fsS "$HTTP" | jq -er .service  # stable
events | jq '.[] | select(.node == "lab12") |
  {stream, protocol, event, type, resource_names, response_version, nonce}'
```

Find wildcard CDS/LDS subscriptions and named EDS/RDS subscriptions, responses, and their ACKs. Observe which subscriptions depend on parents. A publisher HTTP `200` means the fixture saved a desired snapshot, **not** that Envoy accepted it or that a route is serving.

#### Observe versions, nonces, and rejection

Author `rds-canary.json` as a partial snapshot containing just the `rds` list, with the route selecting `canary_pool`. Author `rds-invalid.json` as another partial snapshot with the same route table but an empty `domains` list. Unlike a malformed protobuf or unknown field that returns HTTP `400` from the publisher, the empty list passes the publisher's protobuf parsing and reaches Envoy for semantic validation.

```sh
good=$(publish rds-canary.json) && await_xds ack rds "$good"
curl -fsS "$HTTP" | jq -er .service  # canary
bad=$(publish rds-invalid.json) && await_xds nack rds "$bad"
events | jq '.[] | select(.node == "lab12" and .type == "rds")'
curl -fsS "$HTTP" | jq -er .service  # still canary
sh lab.sh admin /config_dump | jq '.configs[] | .dynamic_route_configs[]? |
  {version_info, name: .route_config.name, error_state}'
```

Match each response and ACK/NACK by **stream, type, and nonce**. The NACK gives the rejected `response_version` and error but keeps the last accepted `client_version`. SotW versions are opaque and per type; the stream-scoped nonce identifies a particular response, even if a version is sent again. A NACK does not guarantee rollback of every resource in a multi-resource response; this experiment changes one route table.

Repair the **desired snapshot** before the restart exercise; last accepted traffic on a running proxy is not the same as the last published snapshot a new proxy receives.

```sh
repaired=$(publish rds-canary.json) && await_xds ack rds "$repaired"
sh lab.sh admin /server_info | jq .uptime_current_epoch
```

#### Restart only the management server

In another terminal, generate continuous traffic (`Ctrl-C` to stop):

```sh
while :; do
  curl -fsS --max-time 2 http://127.0.0.1:8080/lab12 | jq -er .service
  sleep 1
done
```

In the original terminal:

```sh
sh lab.sh compose stop xds
sh lab.sh admin '/stats?filter=connected_state'
curl -fsS "$HTTP" | jq -er .service  # still canary
sh lab.sh up xds
await_xds ack rds "$repaired"
events | jq '.[] | select(.node == "lab12" and .type == "rds")'
sh lab.sh admin /server_info | jq .uptime_current_epoch
```

The fixture's snapshots survive in `.state/xds-server/snapshots.json` (container `/state/snapshots.json`); the in-memory event history clears. On a new stream SotW reports the previously accepted version in its first RDS subscription. This fixture reoffers its persisted desired version, with a different nonce and stream ID. Envoy's uptime keeps increasing and traffic uses its cached config throughout. Cached state cannot incorporate new publications while disconnected; this does not demonstrate that a fresh Envoy can boot without xDS.

#### Break and then stage the route/cluster dependency

Author two more partial snapshots: `cds-stable-only.json` publishes only the unchanged baseline `stable_pool` in `cds`; `rds-strict.json` matches the canary route table but enables `validate_clusters`. `publish_baseline` republishes only the selected type from your original `snapshot.json`.

1. With traffic on canary, run `v=$(publish cds-stable-only.json) && await_xds ack cds "$v"`. Check `curl -sS -o /dev/null -w '%{http_code}\n' "$HTTP"` for `503`, `sh lab.sh compose logs --tail=20 envoy` for `cluster_not_found` / `NC`, and `sh lab.sh admin /clusters` for the missing `canary_pool`. The accepted route table outlived its target. This is not an EDS empty-membership failure (`no_healthy_upstream` / `UH`).
2. Recover stable traffic with `v=$(publish_baseline rds) && await_xds ack rds "$v"`. While canary is still absent, run `v=$(publish rds-strict.json) && await_xds nack rds "$v"`. Read the unknown-cluster error in `/events` and verify that `stable` still serves.
3. **Add before referencing:** Resume the continuous traffic probe in the other terminal to record the staged cutover. Run `v=$(publish_baseline cds) && await_xds ack cds "$v"`. Look for an EDS subscription for `canary_pool`; wait for `canary_members` to report `1`. Inspect `dynamic_warming_clusters` versus `dynamic_active_clusters` in `/config_dump`; warming may be brief with an available assignment. Only after the cluster is active, run `v=$(publish rds-canary.json) && await_xds ack rds "$v"` and verify canary traffic.
4. **Remove after dereferencing:** run `v=$(publish_baseline rds) && await_xds ack rds "$v"`. Verify stable traffic, then run `v=$(publish cds-stable-only.json) && await_xds ack cds "$v"` and confirm no interruption. Restore both clusters with `v=$(publish_baseline cds) && await_xds ack cds "$v"`; leave traffic on stable. Save the CDS response events if needed for comparing SotW and delta.

A first or updated listener may warm waiting for RDS; an EDS-backed cluster may warm waiting for an assignment. A successfully ACKed update need not be active yet. ADS orders messages on one stream but is not a cross-type transaction. This fixture does not hold a route publication behind an active-state check. See Envoy's [warming and eventual-consistency rules](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-docs/xds_protocol#resource-warming).

### Repeat removal and endpoint updates using delta ADS

Derive `configs/lab12/envoy-delta.yaml` from your ADS bootstrap, changing only the ADS API type to `DELTA_GRPC`. Run it once: the transport choice is a bootstrap change. Confirm `stable` and initial `delta` ACKs on `/events`. Now remove and restore canary without restarting Envoy:

```sh
sh lab.sh run "$S/envoy-delta.yaml"
curl -fsS "$HTTP" | jq -er .service  # stable
events | jq '.[] | select(.node == "lab12" and .protocol == "delta" and .event == "ack")'

v=$(publish cds-stable-only.json) && await_xds ack cds "$v"
curl -fsS "$HTTP" | jq -er .service  # stable
v=$(publish_baseline cds) && await_xds ack cds "$v"
events | jq '.[] | select(.node == "lab12" and .type == "cds" and .event == "response") |
  {protocol, response_version, resource_names, removed_resources, resource_versions}'
```

Compare the SotW remove/restore responses with delta. SotW sends the complete CDS set, where omission deletes canary. Delta names `canary_pool` in `removed_resources` on removal and sends only `canary_pool` when it is added back. Delta has `resource_versions` per resource (content hashes here); `response_version` is delta's diagnostic `system_version_info`, not the client's accepted version. ACK/NACK still matches a nonce. Watch `initial_resource_versions` on a delta reconnect if you repeat the xDS restart.

Author `eds-mixed.json` as a partial snapshot. Retain the stable assignment and add the stable endpoint to the canary assignment. Include **both** assignments in `eds` since the HTTP API replaces the whole type. Confirm that the delta response contains only the changed `canary_pool` assignment. An endpoint change is a whole `ClusterLoadAssignment` update in either transport, not a patch to individual endpoints.

```sh
v=$(publish eds-mixed.json) && await_xds ack eds "$v"
events | jq --arg version "$v" '.[] | select(.node == "lab12" and .event == "response"
  and .response_version == $version) | {protocol, resource_names, resource_versions}'
v=$(publish rds-canary.json) && await_xds ack rds "$v"
canary_members  # 2
for i in 1 2 3 4 5 6; do curl -fsS "$HTTP" | jq -er .service; done
v=$(publish_baseline eds) && await_xds ack eds "$v"
canary_members  # 1
curl -fsS "$HTTP" | jq -er .service  # canary
```

**Recovery:** Check the backend IPs, `sh lab.sh compose logs --tail=40 xds envoy`, and the active/warming resources on `/config_dump`. To undo lab experiments, rerun the `resolve` calls if needed, republish `snapshot.json`, and wait for ACK and good traffic. To exit the lab use `sh lab.sh down`; saved snapshots remain on disk. Keep capstone IDs distinct from `lab12`.

**Completion:** Record stable-to-canary traffic and endpoint membership changes without an Envoy restart, an invalid single-route publication and its matching NACK with traffic unchanged, uninterrupted traffic through the management restart, an out-of-order `503` and a staged update without a `503`, and the different SotW/delta deletion messages.

**Interview drill:** A route refers to a cluster that does not exist yet. Explain how `validate_clusters`, active vs. warming state, and transport ordering affect what happens. Which evidence distinguishes a rejected RDS update from an ACKed route that selects a missing cluster, or one that selects a cluster with no healthy endpoints?

### Publish your capstone resources

- `PUT http://127.0.0.1:18001/snapshot` sets the shared desired state; `PUT /snapshot/<node-id>` sets resource-type overrides for that exact bootstrap `node.id` (URL-encode unusual characters). Unset types use the shared group; node overrides take precedence. `GET /events` gives the last 200 events across nodes/streams; use `sh lab.sh compose logs xds` for the server's JSON-line log.
- Send one YAML or JSON mapping with any of `lds`, `rds`, `cds`, `eds`, each a list of v3 protobuf resource objects (`@type` optional on list items; include it in nested `typed_config`/`Any` objects). A list replaces that whole resource type, not a merge by name. An omitted key leaves that type alone; `[]` explicitly empties the list. In SotW only LDS/CDS infer deletion from omission, so remove leaf references via the parent, or update an existing EDS assignment to contain no endpoints if that is the intended operation.
- Include an optional opaque string `version` (quote numeric-looking strings in YAML) to label the published types; omit it for a persistent `revision-N` label. Use a distinct version per new update of a type. The HTTP API parses against the pinned `xds-protos` descriptor set but deliberately does not enforce Envoy's semantic or dependency checks. Use both `/events` and the proxy admin to confirm active state.
- Publish your **rendered** snapshot to the appropriate node ID per [the capstone exercise](capstone.md). Use a static management cluster on each proxy and a distinct `node.id` for any proxy that needs different resources. The publisher lives in `fixtures/xds/server.py`; the ports are unauthenticated lab-only interfaces. It serves ADS for LDS/RDS/CDS/EDS, not a production control plane or remote SDS.
