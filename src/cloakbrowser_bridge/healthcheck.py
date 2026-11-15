"""Cheap event-loop health probe; never starts a browser or touches memory."""
import os
import urllib.request


def main() -> None:
    port = int(os.getenv("CLOAK_HTTP_PORT", "3000"))
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as response:
        if response.status != 200:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
