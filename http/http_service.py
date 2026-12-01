#!/usr/bin/env python3
"""Small configurable HTTP JSON service for the envoy-study lab."""

import argparse
import json
import re
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_FAULT = {"status": 200, "delay_ms": 0, "healthy": True, "reset": False}


def send_json(handler, code, payload):
    body = json.dumps(payload).encode("utf-8")
    try:
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        # A proxy can abandon an attempt before this backend finishes.
        handler.close_connection = True


REDACTED_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-api-key",
}


class ServiceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path.partition("?")[0] == "/health":
            with self.server.state_lock:
                healthy = self.server.fault["healthy"]
            send_json(self, 200 if healthy else 503, {"healthy": healthy})
            return
        self.respond()

    def do_POST(self):
        # Consume the request before responding on a persistent HTTP/1.1 socket.
        length = self.headers.get("Content-Length", "0")
        if not re.fullmatch(r"[0-9]{1,6}", length) or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self.send_error(400, "Use a fixed-length request body under 1 MB")
            return
        self.rfile.read(int(length))
        self.respond()

    def respond(self):
        with self.server.state_lock:
            fault = self.server.fault.copy()
            self.server.requests += 1
            if self.command == "POST":
                self.server.writes += 1
            writes = self.server.writes

        time.sleep(fault["delay_ms"] / 1000)
        if fault["reset"]:
            self.log_request("reset")
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            # Close before socketserver's usual shutdown(SHUT_WR), which sends a FIN.
            self.connection.close()
            self.close_connection = True
            return

        headers = [
            {
                "name": name,
                "value": "[REDACTED]" if name.lower() in REDACTED_HEADERS else value,
            }
            for name, value in self.headers.items()
        ]
        payload = {
            "service": self.server.service_name,
            "version": self.server.service_version,
            "hostname": socket.gethostname(),
            "method": self.command,
            "path": self.path,
            "writes": writes,
            "headers": headers,
        }
        send_json(self, fault["status"], payload)


class ControlHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/fault":
            self.send_error(404)
            return
        app = self.server.app
        with app.state_lock:
            state = {**app.fault, "requests": app.requests, "writes": app.writes}
        send_json(self, 200, state)

    def do_POST(self):
        if self.path != "/fault":
            self.send_error(404)
            return
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,3}", length):
            self.send_error(400, "Expected a short JSON object")
            return
        try:
            changes = json.loads(self.rfile.read(int(length)))
            if not isinstance(changes, dict):
                raise ValueError
            for key, value in changes.items():
                if key == "status" and type(value) is int and 200 <= value <= 599 and value not in (204, 205, 304):
                    continue
                if key == "delay_ms" and type(value) is int and 0 <= value <= 60000:
                    continue
                if key in ("healthy", "reset") and type(value) is bool:
                    continue
                raise ValueError
        except ValueError:
            self.send_error(400, "Accepted fields: status (with a body), delay_ms (0-60000), healthy, reset")
            return

        app = self.server.app
        with app.state_lock:
            app.fault.update(changes or DEFAULT_FAULT)
        self.do_GET()


def main():
    parser = argparse.ArgumentParser(description="Return service metadata and request headers as JSON.")
    parser.add_argument("--name", required=True, help="Service name returned in JSON")
    parser.add_argument("--version", required=True, help="Service version returned in JSON")
    parser.add_argument("--bind", default="127.0.0.1", help="Address to listen on")
    parser.add_argument("--port", type=int, required=True, help="TCP port to listen on")
    parser.add_argument("--control-port", type=int, help="Optional loopback-only fault controller")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.bind, args.port), ServiceHandler)
    server.service_name = args.name
    server.service_version = args.version
    server.state_lock = threading.Lock()
    server.fault = DEFAULT_FAULT.copy()
    server.requests = server.writes = 0
    control = None
    if args.control_port is not None:
        control = ThreadingHTTPServer(("127.0.0.1", args.control_port), ControlHandler)
        control.app = server
        threading.Thread(target=control.serve_forever, daemon=True).start()
    print(f"Serving {args.name} {args.version} on {args.bind}:{args.port}", flush=True)
    try:
        server.serve_forever()
    finally:
        if control is not None:
            control.shutdown()
            control.server_close()
        server.server_close()


if __name__ == "__main__":
    main()
