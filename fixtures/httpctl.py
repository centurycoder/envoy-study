"""Send a fault update to the HTTP fixture from within its network namespace."""

import json
import sys
import urllib.error
import urllib.request


def main(args):
    body = None
    if args == ["clear"]:
        body = b"{}"
    elif args:
        updates = {}
        for arg in args:
            key, sep, raw = arg.partition("=")
            if not sep or key not in ("status", "delay_ms", "healthy", "reset"):
                raise SystemExit(f"Unknown fault setting: {arg}")
            try:
                updates[key] = json.loads(raw)
            except ValueError:
                raise SystemExit(f"Expected a number or true/false: {arg}") from None
        body = json.dumps(updates).encode()
    request = urllib.request.Request("http://127.0.0.1:18080/fault", data=body)
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            print(response.read().decode())
    except urllib.error.HTTPError as error:
        raise SystemExit(f"Fault update rejected: {error.reason}") from None
    except OSError as error:
        raise SystemExit(f"Cannot reach the fixture's loopback controller: {error}") from None


if __name__ == "__main__":
    main(sys.argv[1:])
