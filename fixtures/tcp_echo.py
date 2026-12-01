"""Echo raw TCP on 9000 and TCP with a required PROXY v1 header on 9001."""

import ipaddress
import socketserver
import threading


def proxy_source(line):
    if not line.endswith(b"\r\n"):
        raise ValueError("missing CRLF")
    signature, family, source, destination, source_port, destination_port = line.decode("ascii").split()
    version = {"TCP4": 4, "TCP6": 6}.get(family)
    if (signature != "PROXY" or ipaddress.ip_address(source).version != version
            or ipaddress.ip_address(destination).version != version):
        raise ValueError("invalid address family")
    if not all(0 <= int(port) <= 65535 for port in (source_port, destination_port)):
        raise ValueError("invalid port")
    return source, int(source_port)


class Echo(socketserver.StreamRequestHandler):
    def handle(self):
        print(f"tcp-echo:{self.server.server_address[1]} peer={self.client_address}", flush=True)
        try:
            while data := self.rfile.read1(65536):
                self.wfile.write(data)
        except ConnectionError:
            pass


class ProxyEcho(Echo):
    def handle(self):
        try:
            client = proxy_source(self.rfile.readline(108))
        except ValueError as exc:
            print(f"tcp-echo:9001 rejected PROXY header from {self.client_address}: {exc}", flush=True)
            return
        except ConnectionError:
            return
        print(f"tcp-echo:9001 advertised_client={client}", flush=True)
        super().handle()


class EchoServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    with EchoServer(("0.0.0.0", 9000), Echo) as raw, EchoServer(("0.0.0.0", 9001), ProxyEcho) as proxy:
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        print("tcp-echo: raw 9000; PROXY v1 required on 9001", flush=True)
        raw.serve_forever()


if __name__ == "__main__":
    main()
