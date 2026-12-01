"""HTTP ext_authz fixture; trust only headers sanitized and set by Envoy."""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class AuthorizationHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        allowed = (
            self.path.partition("?")[0] == "/check/admin"
            and self.headers.get_all("x-lab-sub") == ["alice"]
            and self.headers.get_all("x-lab-role") == ["admin"]
        )
        self.send_response(HTTPStatus.OK if allowed else HTTPStatus.FORBIDDEN)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_error(self, code, message=None, explain=None):
        if code == HTTPStatus.NOT_IMPLEMENTED:
            # Unhandled methods are policy denials, not auth service outages.
            code, message, explain = HTTPStatus.FORBIDDEN, None, None
        super().send_error(code, message, explain)


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", 8080), AuthorizationHandler) as server:
        print("Authorization fixture listening on :8080", flush=True)
        server.serve_forever()
