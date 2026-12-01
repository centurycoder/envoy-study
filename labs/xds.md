# Lab 12 — xDS dynamic configuration

**Role:** Control plane · **Goal:** Update routes and endpoints without restarting Envoy, and distinguish transport, validation, warming, and traffic failures.

Use Envoy v1.40.2 via the root `lab.sh` runner. Run the commands from the repository root with Docker Compose v2, `curl`, and `jq` in a POSIX-style shell. The commands reuse shell variables; set them again in a new terminal. Only the bootstrap and exercises are yours to author: the seed resources and management server are supplied. For filesystem SDS and certificate rotation, see Lab 5 in [Networking labs](networking.md).

| Discovery | v3 resource | Name or reference in this lab |
|---|---|---|
| LDS | `envoy.config.listener.v3.Listener` | `lab12_http`, HTTP at `0.0.0.0:8080` |
| RDS | `envoy.config.route.v3.RouteConfiguration` | HCM `rds.route_config_name: lab12_routes` |
| CDS | `envoy.config.cluster.v3.Cluster` | `stable_pool`, `canary_pool` |
| EDS | `envoy.config.endpoint.v3.ClusterLoadAssignment` | `cluster_name` matches its CDS cluster (no `eds_cluster_config.service_name` override) |

## 1. Load a resource graph from files

Start the backends and resolve their **container** IP addresses from the Compose network. These are literal endpoint addresses for EDS; do not use host port `18081`/`18082` or substitute Docker DNS names into a bare EDS `socket_address.address`. Regenerate the assignments after replacing the backend containers if their IPs change.

```sh
sh lab.sh up stable canary
sh lab.sh fault stable clear
sh lab.sh fault canary clear
W=.state/xds/lab12
SEED=fixtures/xds/filesystem
HTTP=http://127.0.0.1:8080/lab12
mkdir -p "$W"
cp "$SEED/lds.json" "$SEED/rds.json" "$SEED/cds.json" "$W/"

resolve() {
  sh lab.sh compose exec -T stable python -c \
    'import socket, sys; print(socket.gethostbyname(sys.argv[1]))' "$1"
}
STABLE_IP=$(resolve stable)
CANARY_IP=$(resolve canary)
jq --arg stable "$STABLE_IP" --arg canary "$CANARY_IP" \
  '(.resources[].endpoints[].lb_endpoints[].endpoint.address.socket_address.address) |=
    if . == "STABLE_IP" then $stable else $canary end' \
  "$SEED/eds.template.json" > "$W/eds-full.json"
for pool in stable canary; do
  jq --arg pool "${pool}_pool" '.resources |= map(select(.cluster_name == $pool))' \
    "$W/eds-full.json" > "$W/eds-$pool.json"
done
```

The files are v3 [`DiscoveryResponse`](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-v3/service/discovery/v3/discovery.proto.html) messages: `version_info`, `type_url`, and an array of `resources` with protobuf `@type` tags. The two filesystem EDS subscriptions need separate files: the EDS cluster consumes one assignment, and the filesystem transport does not filter a shared response by subscribed name.

Write `$W/fs.yaml` as a bootstrap. Set `admin.address.socket_address` to `127.0.0.1:9901`; do not define static listeners or clusters. Under `dynamic_resources`, set `lds_config` and `cds_config` to `resource_api_version: V3` plus a `path_config_source` with `poll_interval: 1s` and `path: /xds/lab12/lds.json` or `/xds/lab12/cds.json`, respectively. The provided listener's HCM `rds.config_source` and the clusters' `eds_cluster_config.eds_config` point to the leaf files. Polling makes updates portable across Docker bind mounts; still replace files atomically, not in place.

```sh
sh lab.sh run "$W/fs.yaml"
curl -fsS "$HTTP" | jq -r .service      # stable
sh lab.sh admin '/config_dump?include_eds' | jq -r '.configs[]."@type"'
sh lab.sh admin /server_info | jq .uptime_current_epoch
```

Switch the catch-all route to `canary_pool` and wait for `canary`. Then append the stable endpoint to the **canary** assignment. Wait until membership is `2`; requests now hit both backends. Restore the original single assignment; membership returns to `1` and only `canary` answers. Repeat the uptime check: nothing in this block restarts Envoy.

```sh
jq '.version_info="fs-rds-2" | .resources[0].virtual_hosts[0].routes[0].route.cluster="canary_pool"' \
  "$SEED/rds.json" > "$W/rds.next" && mv "$W/rds.next" "$W/rds.json"
curl -fsS "$HTTP" | jq -r .service

jq --slurpfile stable "$W/eds-stable.json" '
  .version_info="fs-eds-2" |
  .resources[0].endpoints[0].lb_endpoints += $stable[0].resources[0].endpoints[0].lb_endpoints
' "$W/eds-canary.json" > "$W/eds-canary.next" && mv "$W/eds-canary.next" "$W/eds-canary.json"
sh lab.sh admin '/stats?filter=^cluster[.]canary_pool[.]membership_total$'
for i in 1 2 3 4 5 6; do curl -fsS "$HTTP" | jq -r .service; done

jq '.version_info="fs-eds-3" | .resources |= map(select(.cluster_name == "canary_pool"))' \
  "$W/eds-full.json" > "$W/eds-canary.next" && mv "$W/eds-canary.next" "$W/eds-canary.json"
sh lab.sh admin '/stats?filter=^cluster[.]canary_pool[.]membership_total$'
```

Save the valid RDS file and try a deliberately invalid virtual host (`domains: []`). The response still comes from `canary`; look for an update rejection/failure in Envoy stats or logs. Restore the saved valid file under a new `version_info`. With files there is no remote ACK/NACK, only Envoy's state, logs and counters.

```sh
cp "$W/rds.json" "$W/rds-good.json"
jq '.version_info="fs-rds-bad" | .resources[0].virtual_hosts[0].domains=[]' \
  "$W/rds-good.json" > "$W/rds.next" && mv "$W/rds.next" "$W/rds.json"
# After the next poll:
curl -fsS "$HTTP" | jq -r .service
sh lab.sh admin '/stats?filter=update_(rejected%7Cfailure)'
sh lab.sh compose logs --tail=20 envoy
jq '.version_info="fs-rds-3"' "$W/rds-good.json" > "$W/rds.next" && mv "$W/rds.next" "$W/rds.json"
```

## 2. Move the same graph to SotW ADS

Start the supplied server; gRPC `xds:18000` is internal to Compose and **not** the host publisher. The host publisher listens on `127.0.0.1:18001`.

```sh
sh lab.sh up xds
P=http://127.0.0.1:18001
PUB=$P/snapshot/lab12
curl -fsS --retry 10 --retry-connrefused "$P/health"
publish() {
  curl -fsS -X PUT -H 'Content-Type: application/yaml' --data-binary "@$1" "$PUB"
}
publish_group() {
  jq --arg kind "$1" --arg version "$2" '{version: $version, ($kind): .}' "$3" |
    curl -fsS -X PUT -H 'Content-Type: application/json' --data-binary @- "$PUB"
}
events() { curl -fsS "$P/events"; }
await_xds() {
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if events | jq -e --arg event "$1" --arg version "$2" \
      'any(.[]; .node == "lab12" and .event == $event and .response_version == $version)' >/dev/null; then
      return 0
    fi
    sleep 1
  done
  printf 'No %s for %s; inspect /events and Envoy logs.\n' "$1" "$2" >&2
  return 1
}
```

Convert the leaf config sources inside the supplied resources to `ads: {}`. The publisher accepts the raw protobuf objects under `lds`, `rds`, `cds`, and `eds`, rather than the filesystem `DiscoveryResponse` envelopes. The baseline uses the original stable route.

```sh
jq -s '{version: "lab12-1", lds: .[0].resources, cds: .[1].resources,
        rds: .[2].resources, eds: .[3].resources} |
       .lds[].filter_chains[].filters[].typed_config.rds.config_source = {resource_api_version:"V3", ads:{}} |
       .cds[].eds_cluster_config.eds_config = {resource_api_version:"V3", ads:{}}' \
  "$W/lds.json" "$W/cds.json" "$SEED/rds.json" "$W/eds-full.json" > "$W/ads.json"
publish "$W/ads.json"
```

Author `$W/ads.yaml`. Keep the admin address; set `node.id: lab12` and `node.cluster: envoy-study`. Put `ads: {}` and `resource_api_version: V3` in both `dynamic_resources.lds_config` and `dynamic_resources.cds_config`. Add `dynamic_resources.ads_config`:

```yaml
api_type: GRPC
transport_api_version: V3
set_node_on_first_message_only: true
grpc_services:
  - envoy_grpc:
      cluster_name: xds_control
```

In `static_resources.clusters`, define `xds_control` as a `STRICT_DNS` cluster with `connect_timeout: 1s`. Its `load_assignment.cluster_name` must be `xds_control`, with a single endpoint socket `xds:18000`. Configure plaintext HTTP/2 using this cluster's `typed_extension_protocol_options` (no upstream TLS in this fixture):

```yaml
envoy.extensions.upstreams.http.v3.HttpProtocolOptions:
  "@type": type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions
  explicit_http_config:
    http2_protocol_options: {}
```

Keep the management-server cluster static so a discovery outage cannot remove the connection needed to obtain discovery resources.

```sh
sh lab.sh run "$W/ads.yaml"
curl -fsS "$HTTP" | jq -r .service  # stable
events | jq '.[] | select(.node == "lab12") | {protocol,event,type,resource_names,response_version,nonce}'
```

Find wildcard CDS/LDS subscriptions and named EDS/RDS subscriptions, `response` events, and their ACKs. Observe that EDS and RDS subscriptions depend on parents. A publisher HTTP `200` means the fixture saved a desired snapshot, **not** that Envoy accepted it or that a route is serving.

## 3. Observe versions, nonces, and rejection

```sh
jq '.rds | .[0].virtual_hosts[0].routes[0].route.cluster="canary_pool"' "$W/ads.json" > "$W/rds-canary.json"
jq '.[0].virtual_hosts[0].domains=[]' "$W/rds-canary.json" > "$W/rds-invalid.json"
publish_group rds lab12-route-2 "$W/rds-canary.json"
await_xds ack lab12-route-2
curl -fsS "$HTTP" | jq -r .service  # canary after the ACK
publish_group rds lab12-route-bad "$W/rds-invalid.json"
await_xds nack lab12-route-bad
events | jq '.[] | select(.node == "lab12" and .type == "rds")'
curl -fsS "$HTTP" | jq -r .service  # still canary
sh lab.sh admin /config_dump | jq '.configs[] | .dynamic_route_configs[]? |
  {version_info, name: .route_config.name, error_state}'
```

Match each `response` and its `ack` or `nack` using `nonce` **and** the stream/type. For the bad response, `response_version` is `lab12-route-bad`, `client_version` remains `lab12-route-2`, and `error` describes why Envoy rejected it. The version labels are opaque and per type; the stream-scoped nonce identifies a particular response, even if a version is sent again. A NACK does not guarantee rollback of *every* resource in a multi-resource response; this test deliberately changes one invalid route table. A malformed protobuf shape (such as an unknown `rds` resource field) is different: the API returns `400` before publishing anything, so there is no Envoy NACK.

Repair the **desired snapshot** before the restart exercise; last accepted traffic on a running proxy is not the same as the last published snapshot a new proxy receives.

```sh
publish_group rds lab12-route-3 "$W/rds-canary.json"
await_xds ack lab12-route-3
sh lab.sh admin /server_info | jq .uptime_current_epoch
```

## 4. Restart only the management server

In one terminal, run continuous traffic (`Ctrl-C` to stop):

```sh
while :; do curl -fsS --max-time 2 http://127.0.0.1:8080/lab12 | jq -r .service; sleep 1; done
```

In the original terminal:

```sh
sh lab.sh compose stop xds
sh lab.sh admin '/stats?filter=connected_state'
curl -fsS "$HTTP" | jq -r .service  # still canary while xDS is down
sh lab.sh up xds
# Wait for reconnect; rerun these if necessary:
events | jq '.[] | select(.node == "lab12" and .type == "rds")'
sh lab.sh admin /server_info | jq .uptime_current_epoch
```

The fixture's snapshots survive in `.state/xds-server/snapshots.json` (container `/state/snapshots.json`); the in-memory event history clears. On a new stream SotW reports the previously accepted version in its first RDS subscription. This fixture reoffers its persisted desired version, with a different nonce and stream ID. Envoy's uptime keeps increasing and traffic uses its cached config throughout. Cached state is stale in the sense that it cannot incorporate a new publication until reconnect; this does not demonstrate that a fresh Envoy can boot while xDS is unavailable.

## 5. Break and then stage the route/cluster dependency

Prepare resource lists for individual publications:

```sh
jq '.cds' "$W/ads.json" > "$W/cds-both.json"
jq '[.cds[] | select(.name == "stable_pool")]' "$W/ads.json" > "$W/cds-stable-only.json"
jq '.rds' "$W/ads.json" > "$W/rds-stable.json"
jq '.[0].validate_clusters=true' "$W/rds-canary.json" > "$W/rds-validate-clusters.json"
```

1. With traffic on canary, publish `publish_group cds lab12-cds-wrong-order "$W/cds-stable-only.json"`. After CDS ACKs, `curl -sS -o /dev/null -w '%{http_code}\n' "$HTTP"` should give `503`. Check `sh lab.sh compose logs --tail=20 envoy` for `cluster_not_found` / `NC` and `sh lab.sh admin /clusters` for the missing `canary_pool`. The route table is unchanged; with `validate_clusters: false`, it can outlive its target. This is not an EDS empty-membership failure (`no_healthy_upstream` / `UH`).
2. Recover traffic with `publish_group rds lab12-route-stable "$W/rds-stable.json"`. Now push `publish_group rds lab12-route-strict "$W/rds-validate-clusters.json"` while canary is absent. Expect an RDS NACK for the unknown cluster; verify `stable` still serves.
3. Add before referencing: `publish_group cds lab12-cds-restore "$W/cds-both.json"`. Look for an EDS subscription for `canary_pool` and wait for `sh lab.sh admin '/stats?filter=^cluster[.]canary_pool[.]membership_total$'` to report `1`. Inspect `dynamic_warming_clusters` versus `dynamic_active_clusters` in `/config_dump`; warming may be brief with an available assignment. Publish `publish_group rds lab12-route-safe "$W/rds-canary.json"` and verify `canary` serves.
4. Remove after dereferencing: publish `publish_group rds lab12-route-dereference "$W/rds-stable.json"`; wait for stable traffic before `publish_group cds lab12-cds-safe-remove "$W/cds-stable-only.json"`. Requests continue to return `stable`. Restore both clusters with `publish_group cds lab12-cds-sotw-both "$W/cds-both.json"` and leave traffic on stable for the next step.

A first or updated listener may warm waiting for RDS; an EDS-backed cluster may warm waiting for an assignment. A successfully ACKed update need not be active yet. For a live rollout: publish dependencies, check active state and traffic, switch dependent routes, then remove obsolete resources. ADS orders messages on one stream but it is not a cross-type transaction. This fixture does not hold a route publication behind an active-state check. See Envoy's [warming and eventual-consistency rules](https://www.envoyproxy.io/docs/envoy/v1.40.2/api-docs/xds_protocol#resource-warming).

## 6. Repeat removal using delta ADS

Copy `$W/ads.yaml` to `$W/delta.yaml` and change only `dynamic_resources.ads_config.api_type` from `GRPC` to `DELTA_GRPC`. Run `sh lab.sh run "$W/delta.yaml"` once: changing transports is a bootstrap change, not a dynamic update. Confirm `stable` and initial `delta` ACKs on `/events`. Now remove and restore canary without restarting Envoy:

```sh
publish_group cds lab12-cds-delta-remove "$W/cds-stable-only.json"
await_xds ack lab12-cds-delta-remove
events | jq '.[] | select(.node == "lab12" and .protocol == "delta" and .type == "cds")'
publish_group cds lab12-cds-delta-add "$W/cds-both.json"
await_xds ack lab12-cds-delta-add
curl -fsS "$HTTP" | jq -r .service  # stable
events | jq '.[] | select(.node == "lab12" and .type == "cds" and .event == "response") |
  {protocol, response_version, resource_names, removed_resources, resource_versions}'
```

Compare the SotW remove/restore responses against the delta ones. SotW sends the complete CDS set (omission deletes canary); delta remove names `canary_pool` in `removed_resources` with no unchanged stable cluster, and delta add sends only `canary_pool`. In delta, `resource_versions` contains per-resource versions (content hashes here); `response_version` is delta's diagnostic `system_version_info`, not the client's accepted version. ACK/NACK still matches a nonce. Watch `initial_resource_versions` on a delta reconnect if you repeat the xDS restart. An endpoint change is still a whole `ClusterLoadAssignment` update in either transport; delta is not a patch to individual `lb_endpoints`.

Verify that EDS is also live over ADS. Change only the `canary_pool` assignment, but publish both assignments since the API replaces the whole type. Only the changed `canary_pool` assignment should appear in the delta response. Then select it via RDS, sample both backends, and restore the original EDS membership.

```sh
jq '.eds' "$W/ads.json" > "$W/eds-both.json"
jq '. as $assignments | map(
  if .cluster_name == "canary_pool" then
    .endpoints[0].lb_endpoints +=
      ($assignments[] | select(.cluster_name == "stable_pool") | .endpoints[0].lb_endpoints)
  else . end)' "$W/eds-both.json" > "$W/eds-mixed.json"
publish_group eds lab12-delta-eds-add "$W/eds-mixed.json"
await_xds ack lab12-delta-eds-add
events | jq '.[] | select(.node == "lab12" and .event == "response"
  and .response_version == "lab12-delta-eds-add") | {protocol,resource_names,resource_versions}'
publish_group rds lab12-delta-route-canary "$W/rds-canary.json"
await_xds ack lab12-delta-route-canary
sh lab.sh admin '/stats?filter=^cluster[.]canary_pool[.]membership_total$'  # 2
for i in 1 2 3 4 5 6; do curl -fsS "$HTTP" | jq -r .service; done
publish_group eds lab12-delta-eds-remove "$W/eds-both.json"
await_xds ack lab12-delta-eds-remove
sh lab.sh admin '/stats?filter=^cluster[.]canary_pool[.]membership_total$'  # 1
curl -fsS "$HTTP" | jq -r .service  # canary
```

## Publish your capstone resources

- `PUT http://127.0.0.1:18001/snapshot` sets the shared desired state; `PUT /snapshot/<node-id>` sets resource-type overrides for that exact bootstrap `node.id` (URL-encode unusual characters). Unset types use the shared group; node overrides take precedence. `GET /events` gives the last 200 events across nodes/streams; use `sh lab.sh compose logs xds` for the server's JSON-line log.
- Send one YAML or JSON mapping with any of `lds`, `rds`, `cds`, `eds`, each a list of v3 protobuf resource objects (`@type` optional on list items; include it in nested `typed_config`/`Any` objects). A list replaces that whole resource type, not a merge by name. An omitted key leaves that type alone; `[]` explicitly empties the list. In SotW, only LDS/CDS infer deletion from omission, so remove leaf references via the parent, or update an existing EDS assignment to contain no endpoints if that is the intended operation.
- Include an optional opaque string `version` (quote numeric-looking strings in YAML) to label the published types; omit it for a persistent `revision-N` label. Use a distinct version per new update of a type. The HTTP API parses against the pinned `xds-protos` descriptor set but deliberately does not enforce Envoy's semantic or dependency checks. Use both `/events` and the proxy admin to confirm the active state.
- Publish learner-authored YAML with `curl -fsS -X PUT -H 'Content-Type: application/yaml' --data-binary @configs/ingress-snapshot.yaml http://127.0.0.1:18001/snapshot/ingress` after saving your snapshot at that path. Use the same `xds_control` static cluster on other proxies and set a distinct `node.id` for any proxy that needs different resources. The publisher lives in `fixtures/xds/server.py`; the ports are unauthenticated lab-only interfaces. It serves ADS for LDS/RDS/CDS/EDS, not a production control plane or remote SDS.

**Recovery:** Check the backend IPs, `sh lab.sh compose logs --tail=40 xds envoy`, and the active/warming resources on `/config_dump`. To undo lab experiments, republish `$W/ads.json` with a fresh version and wait for ACK and good traffic (regenerate it if the backend IPs changed). To exit the lab use `sh lab.sh down`; saved snapshots remain on disk. Keep capstone IDs distinct from `lab12`.

**Completion:** Record stable-to-canary traffic and endpoint membership changes without an Envoy restart, an invalid single-route publication and its matching NACK with traffic unchanged, uninterrupted traffic through the management restart, an out-of-order `503` and a staged update without a `503`, and the different SotW/delta deletion messages.

**Interview drill:** A route refers to a cluster that does not exist yet. Explain how `validate_clusters`, active vs. warming state, and transport ordering affect what happens. Which evidence distinguishes a rejected RDS update from an ACKed route that selects a missing cluster, or one that selects a cluster with no healthy endpoints?
