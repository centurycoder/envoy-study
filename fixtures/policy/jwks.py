"""Serve ephemeral lab-only JWKS and mint positive and negative RS256 JWTs."""

import argparse
import base64
import json
import os
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


ISSUER = "https://issuer.envoy-study.test"
AUDIENCE = "envoy-study-api"
KEY_PATH = Path("/tmp/envoy-study-jwt.pem")
KEY_ID = "envoy-study"
JWKS_PATH = "/.well-known/jwks.json"
VARIANTS = (
    "admin", "user", "bad-signature", "wrong-issuer", "wrong-audience", "expired", "no-exp",
)


def base64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def encode_int(value):
    return base64url(value.to_bytes((value.bit_length() + 7) // 8, "big")).decode("ascii")


def encode_json(value):
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def generate_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def serve():
    key = generate_key()
    public = key.public_key().public_numbers()
    jwks = encode_json({"keys": [{
        "kty": "RSA", "alg": "RS256", "use": "sig", "kid": KEY_ID,
        "n": encode_int(public.n), "e": encode_int(public.e),
    }]})

    class JwksHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != JWKS_PATH:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(jwks)))
            self.end_headers()
            self.wfile.write(jwks)

    with ThreadingHTTPServer(("0.0.0.0", 8080), JwksHandler) as server:
        temporary_key = KEY_PATH.with_suffix(".tmp")
        with os.fdopen(os.open(temporary_key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
            handle.write(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))
        temporary_key.replace(KEY_PATH)
        print(f"JWKS fixture listening on :8080{JWKS_PATH}", flush=True)
        server.serve_forever()


def token(variant):
    key = serialization.load_pem_private_key(KEY_PATH.read_bytes(), password=None)
    now = int(time.time())
    is_user = variant == "user"
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "bob" if is_user else "alice",
        "role": "user" if is_user else "admin",
        "iat": now,
        "exp": now + 3600,
    }
    if variant == "bad-signature":
        key = generate_key()  # The untrusted signing key still uses the advertised kid.
    elif variant == "wrong-issuer":
        claims["iss"] = "https://other.envoy-study.test"
    elif variant == "wrong-audience":
        claims["aud"] = "some-other-api"
    elif variant == "expired":
        claims["iat"], claims["exp"] = now - 3600, now - 300
    elif variant == "no-exp":
        del claims["exp"]
    header = {"alg": "RS256", "typ": "JWT", "kid": KEY_ID}
    body = b".".join((base64url(encode_json(header)), base64url(encode_json(claims))))
    signature = key.sign(body, padding.PKCS1v15(), hashes.SHA256())
    return b".".join((body, base64url(signature))).decode("ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("token").add_argument("variant", choices=VARIANTS)
    args = parser.parse_args()
    if args.command == "serve":
        serve()
    else:
        try:
            print(token(args.variant))
        except FileNotFoundError:
            parser.exit(1, "JWKS signing key not ready; start jwks and wait for its listening log.\n")


if __name__ == "__main__":
    main()
