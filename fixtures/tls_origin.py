"""Serve a lab-only HTTPS origin that requires its assigned SNI."""

import argparse
import json
import socket
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", choices=("tls-a", "tls-b"))
    parser.add_argument("server_name")
    args = parser.parse_args()

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(f"/certs/{args.name}.pem", f"/certs/{args.name}.key")
    tls.set_alpn_protocols(["http/1.1"])

    def check_server_name(_connection, name, _context):
        if name != args.server_name:
            print(f"{args.name}: rejected SNI {name!r}; expected {args.server_name}", flush=True)
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        return None

    tls.sni_callback = check_server_name
    instance = socket.gethostname()

    class OriginRequest(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({
                "name": args.name,
                "instance": instance,
                "path": self.path,
                "sni": args.server_name,
                "tls_version": self.connection.version(),
            }).encode("utf-8") + b"\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class OriginServer(ThreadingHTTPServer):
        def finish_request(self, request, client_address):
            request.settimeout(5)
            try:
                connection = tls.wrap_socket(request, server_side=True)
            except OSError as exc:
                print(f"{args.name}: handshake failed for {client_address}: {exc}", flush=True)
                return
            with connection:
                super().finish_request(connection, client_address)

    with OriginServer(("0.0.0.0", 8443), OriginRequest) as server:
        print(f"{args.name}: serving {args.server_name} on TCP port 8443", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
