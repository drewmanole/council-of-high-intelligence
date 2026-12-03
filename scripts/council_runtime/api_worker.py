"""Private one-request HTTP worker. Parent enforces a hard wall timeout.

Kept dependency-free and executable with Python -I. No retry, redirect, proxy,
model routing, repository tools, or environment credential discovery.
"""

import http.client
import json
import os
import sys
from urllib.parse import urlsplit


def main() -> int:
    config = json.loads(open(sys.argv[1], encoding="utf-8").read())
    parsed = urlsplit(config["url"])
    connection_class = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_class(parsed.hostname, parsed.port, timeout=config["timeout"])
    try:
        payload = {"model": config["model"], "messages": [{"role": "user", "content": sys.stdin.read()}],
                   "max_tokens": config["max_tokens"], "stream": False}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        connection.request("POST", parsed.path, body=body,
                           headers={"Authorization": "Bearer " + os.environ["COUNCIL_API_KEY"],
                                    "Content-Type": "application/json", "Accept": "application/json"})
        response = connection.getresponse()
        raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            print("API response exceeds 4 MiB", file=sys.stderr)
            return 1
        if not 200 <= response.status < 300:
            # Status/body are retained for diagnosis; parent redacts the known key.
            print(f"HTTP {response.status}: {raw.decode('utf-8', 'replace')}", file=sys.stderr)
            return 1
        sys.stdout.write(raw.decode("utf-8"))
        return 0
    except Exception as exc:
        print(f"HTTP request failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        connection.close()


if __name__ == "__main__":
    sys.exit(main())
