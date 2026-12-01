"""Probe a fixture's loopback TCP port or HTTP readiness endpoint."""

import argparse
import http.client
import socket
from contextlib import closing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("path", nargs="?")
    args = parser.parse_args()
    endpoint = ("127.0.0.1", args.port)

    try:
        if args.path is None:
            socket.create_connection(endpoint, timeout=1).close()
            return

        with closing(http.client.HTTPConnection(*endpoint, timeout=1)) as connection:
            connection.request("GET", args.path)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise SystemExit(f"GET {args.path}: expected 200, got {response.status}")
    except (OSError, http.client.HTTPException) as error:
        raise SystemExit(f"{endpoint[0]}:{endpoint[1]}: {error}") from None


if __name__ == "__main__":
    main()
