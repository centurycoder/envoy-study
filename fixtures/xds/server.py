"""Local learning fixture: publish named protobuf resources over v3 ADS."""

import asyncio
import hashlib
import json
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from importlib.metadata import files
from itertools import count
from pathlib import Path
from threading import Thread
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import grpc
import yaml
from envoy.config.cluster.v3.cluster_pb2 import Cluster
from envoy.config.endpoint.v3.endpoint_pb2 import ClusterLoadAssignment
from envoy.config.listener.v3.listener_pb2 import Listener
from envoy.config.route.v3.route_pb2 import RouteConfiguration
from envoy.service.discovery.v3 import ads_pb2_grpc, discovery_pb2
from google.protobuf import any_pb2, json_format


# Roots precede their dependencies for unsolicited updates on existing streams.
RESOURCE_TYPES = {"cds": Cluster, "eds": ClusterLoadAssignment, "lds": Listener,
                  "rds": RouteConfiguration}
TYPE_URLS = {kind: f"type.googleapis.com/{cls.DESCRIPTOR.full_name}"
             for kind, cls in RESOURCE_TYPES.items()}
KINDS = {url: kind for kind, url in TYPE_URLS.items()}
ROOTS = {"cds", "lds"}
PUBLISHED = object()


@dataclass(frozen=True)
class Resource:
    body: dict
    payload: any_pb2.Any
    digest: str


def parse_resources(kind, bodies):
    if not isinstance(bodies, list):
        raise ValueError(f"{kind} must be a list of protobuf resource objects")
    resources = {}
    for index, body in enumerate(bodies):
        if not isinstance(body, dict):
            raise ValueError(f"{kind}[{index}] must be a protobuf resource object")
        body = body.copy()
        type_url = TYPE_URLS[kind]
        if body.pop("@type", type_url) != type_url:
            raise ValueError(f"{kind}[{index}].@type must be {type_url}")
        try:
            message = json_format.ParseDict(body, RESOURCE_TYPES[kind]())
        except (json_format.ParseError, TypeError, ValueError) as error:
            raise ValueError(f"{kind}[{index}]: {error}") from error
        name = message.cluster_name if kind == "eds" else message.name
        if not name or name in resources:
            raise ValueError(f"{kind}[{index}] needs a nonempty, unique name: {name!r}")
        wire = message.SerializeToString(deterministic=True)
        resources[name] = Resource(
            json_format.MessageToDict(message, preserving_proto_field_name=True),
            any_pb2.Any(type_url=type_url, value=wire),
            hashlib.sha256(wire).hexdigest(),
        )
    return resources


def parse_snapshot(body):
    if not isinstance(body, dict) or set(body) - (RESOURCE_TYPES.keys() | {"version"}):
        raise ValueError("snapshot accepts only version, lds, rds, cds, and eds")
    version = body.get("version")
    if "version" in body and (not isinstance(version, str) or not version.strip()):
        raise ValueError("version must be a nonempty string")
    groups = {kind: parse_resources(kind, body[kind]) for kind in RESOURCE_TYPES if kind in body}
    if not groups:
        raise ValueError("snapshot must contain at least one of lds, rds, cds, or eds")
    return version, groups


@dataclass(frozen=True)
class Group:
    version: str
    revision: int
    resources: dict[str, Resource]


class Store:
    def __init__(self, path):
        self.path = path
        self.revision = 0
        self.snapshots = {}
        self.events = deque(maxlen=200)
        self.streams = set()
        if path.exists():
            saved = json.loads(path.read_text())
            self.revision = saved["revision"]
            self.snapshots = {
                node: {kind: Group(entry["version"], entry["revision"],
                                   parse_resources(kind, entry["resources"]))
                       for kind, entry in groups.items()}
                for node, groups in saved["snapshots"].items()
            }

    def group(self, node, kind):
        return self.snapshots.get(node, {}).get(kind) or self.snapshots.get("", {}).get(kind)

    def record(self, **event):
        self.events.append(event)
        print(json.dumps(event))

    async def recent_events(self):
        return list(self.events)

    async def publish(self, node, version, groups):
        revision = self.revision + 1
        version = version or f"revision-{revision}"
        current = self.snapshots.get(node, {})
        replacement = current.copy()
        for kind, resources in groups.items():
            prior = current.get(kind)
            if prior and prior.version == version:
                if prior.resources != resources:
                    raise ValueError(f"{kind} version {version!r} already names different resources")
            else:
                replacement[kind] = Group(version, revision, resources)
        if replacement != current:
            snapshots = self.snapshots | {node: replacement}
            saved = {"revision": revision, "snapshots": {
                key: {kind: {"version": group.version, "revision": group.revision,
                             "resources": [r.body for r in group.resources.values()]}
                      for kind, group in values.items()}
                for key, values in snapshots.items()
            }}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(saved) + "\n")
            temporary.replace(self.path)
            self.snapshots = snapshots
            self.revision = revision
            self.record(event="publish", node=node or None, version=version, types=list(groups))
            for queue in self.streams:
                queue.put_nowait(PUBLISHED)
        return {"node": node or None, "version": version, "types": list(groups)}


@dataclass
class Watch:
    names: set[str] = field(default_factory=set)
    versions: dict[str, str | None] = field(default_factory=dict)
    resend: set[str] = field(default_factory=set)
    explicit: bool = False
    subscribed: bool = False
    dirty: bool = True
    last_revision: int = 0
    nonce: str = ""
    # (response version, added/updated resource versions, removed resource names)
    pending: tuple[str, dict[str, str], list[str]] | None = None

    def wants(self, name):
        return "*" in self.names or name in self.names

    def subscribe(self, request, delta):
        first = not self.subscribed
        self.subscribed = True
        old_names = self.names.copy()
        if delta:
            if first:
                self.versions.update(request.initial_resource_versions)
                if not request.resource_names_subscribe:
                    self.names.add("*")
            self.names.update(request.resource_names_subscribe)
            self.names.difference_update(request.resource_names_unsubscribe)
            self.resend.update(name for name in request.resource_names_subscribe if self.wants(name))
            self.resend = {name for name in self.resend if self.wants(name)}
            self.versions = {name: v for name, v in self.versions.items() if self.wants(name)}
        else:
            self.explicit |= bool(request.resource_names)
            self.names = set(request.resource_names) if self.explicit else {"*"}
        changed = first or old_names != self.names or (delta and bool(request.resource_names_subscribe))
        self.dirty |= changed
        return changed


class ADS(ads_pb2_grpc.AggregatedDiscoveryServiceServicer):
    def __init__(self, store):
        self.store = store

    async def StreamAggregatedResources(self, requests, context):
        await self.stream(requests, context, delta=False)

    async def DeltaAggregatedResources(self, requests, context):
        await self.stream(requests, context, delta=True)

    async def stream(self, requests, context, *, delta):
        queue = asyncio.Queue()
        self.store.streams.add(queue)
        stream = uuid4().hex
        sequence = count(1)
        protocol = "delta" if delta else "sotw"
        node = None
        watches = {}

        def record(event, kind, **details):
            self.store.record(event=event, stream=stream, protocol=protocol, node=node,
                              type=kind, **details)

        async def receive():
            try:
                async for request in requests:
                    queue.put_nowait(request)
            finally:
                queue.put_nowait(None)

        reader = asyncio.create_task(receive())
        try:
            while (request := await queue.get()) is not None:
                if request is not PUBLISHED:
                    if node is None:
                        node = request.node.id
                    kind = KINDS.get(request.type_url)
                    if kind is None:
                        await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                            f"unsupported ADS type: {request.type_url}")
                    watch = watches.setdefault(kind, Watch())
                    nonce = request.response_nonce
                    if watch.pending is not None and nonce == watch.nonce:
                        version, updates, removals = watch.pending
                        details = {"nonce": nonce, "response_version": version}
                        if not delta:
                            details["client_version"] = request.version_info
                        if request.HasField("error_detail"):
                            # A NACK may be partial. Reconcile all affected names on the next change.
                            for name in (*updates, *removals):
                                if watch.wants(name):
                                    watch.versions[name] = None
                            record("nack", kind, error=request.error_detail.message,
                                   error_code=request.error_detail.code, **details)
                        else:
                            watch.versions.update({name: v for name, v in updates.items()
                                                   if watch.wants(name)})
                            for name in removals:
                                watch.versions.pop(name, None)
                            record("ack", kind, **details)
                        watch.pending = None
                    elif nonce and nonce != watch.nonce:
                        record("stale_nonce", kind, nonce=nonce)
                    if watch.subscribe(request, delta):
                        details = {"resource_names": sorted(watch.names)}
                        if delta:
                            details["initial_resource_versions"] = dict(request.initial_resource_versions)
                        else:
                            details["client_version"] = request.version_info
                        record("subscribe", kind, **details)

                for kind in RESOURCE_TYPES:
                    watch = watches.get(kind)
                    group = self.store.group(node, kind)
                    if not watch or not group or watch.pending is not None or not watch.names:
                        continue
                    if not watch.dirty and watch.last_revision == group.revision:
                        continue
                    first = watch.last_revision == 0
                    watch.dirty = False
                    watch.last_revision = group.revision
                    resources = {name: value for name, value in group.resources.items() if watch.wants(name)}
                    updates = {}
                    removals = []
                    if delta:
                        resources = {name: value for name, value in resources.items()
                                     if value.digest != watch.versions.get(name) or name in watch.resend
                                     or "*" in watch.resend}
                        watch.resend.clear()
                        removals = sorted(watch.versions.keys() - group.resources.keys())
                        if not resources and not removals and not (first and kind in ROOTS and not group.resources):
                            continue
                        updates = {name: value.digest for name, value in resources.items()}
                    elif not resources and kind not in ROOTS:
                        # SotW has no explicit removal for named leaf resources.
                        continue

                    nonce = f"{stream}:{next(sequence)}"
                    watch.nonce = nonce
                    watch.pending = (group.version, updates, removals)
                    if delta:
                        response = discovery_pb2.DeltaDiscoveryResponse(
                            type_url=TYPE_URLS[kind], nonce=nonce, system_version_info=group.version,
                            resources=[discovery_pb2.Resource(name=name, version=value.digest,
                                                             resource=value.payload)
                                       for name, value in resources.items()],
                            removed_resources=removals,
                        )
                    else:
                        response = discovery_pb2.DiscoveryResponse(
                            type_url=TYPE_URLS[kind], nonce=nonce, version_info=group.version,
                            resources=[value.payload for value in resources.values()],
                        )
                    record("response", kind, response_version=group.version, nonce=nonce,
                           resource_names=list(resources), resource_versions=updates,
                           removed_resources=removals)
                    await context.write(response)
        finally:
            self.store.streams.remove(queue)
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


def serve_publisher(store, loop):
    class Publisher(BaseHTTPRequestHandler):
        def reply(self, status, result):
            body = json.dumps(result).encode() + b"\n"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/health":
                self.reply(200, {"status": "ready"})
            elif path == "/events":
                events = asyncio.run_coroutine_threadsafe(store.recent_events(), loop).result()
                self.reply(200, events)
            else:
                self.reply(404, {"error": "use GET /health, GET /events, or PUT /snapshot[/NODE]"})

        def do_PUT(self):
            path = urlsplit(self.path).path
            if path == "/snapshot":
                node = ""
            elif path.startswith("/snapshot/") and path != "/snapshot/":
                node = unquote(path[len("/snapshot/"):])
            else:
                self.reply(404, {"error": "use PUT /snapshot or PUT /snapshot/NODE"})
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 4 * 1024 * 1024:
                    raise ValueError("expected a YAML or JSON body up to 4 MiB")
                version, groups = parse_snapshot(yaml.safe_load(self.rfile.read(size)))
                result = asyncio.run_coroutine_threadsafe(store.publish(node, version, groups), loop).result()
            except (ValueError, yaml.YAMLError, RecursionError) as error:
                self.reply(400, {"error": str(error)})
            except OSError as error:
                self.reply(500, {"error": f"could not persist snapshot: {error}"})
            else:
                self.reply(200, result)

    http = ThreadingHTTPServer(("0.0.0.0", 18001), Publisher)
    Thread(target=http.serve_forever, daemon=True).start()
    return http


async def main():
    # Register extension types for nested protobuf Any fields, not just the lab's router/HCM.
    for path in files("xds-protos"):
        if path.name.endswith("_pb2.py"):
            import_module(".".join(path.with_suffix("").parts))
    store = Store(Path("/state/snapshots.json"))
    server = grpc.aio.server()
    ads_pb2_grpc.add_AggregatedDiscoveryServiceServicer_to_server(ADS(store), server)
    server.add_insecure_port("0.0.0.0:18000")
    await server.start()
    http = serve_publisher(store, asyncio.get_running_loop())
    try:
        await server.wait_for_termination()
    finally:
        http.shutdown()
        http.server_close()
        await server.stop(0)


if __name__ == "__main__":
    asyncio.run(main())
