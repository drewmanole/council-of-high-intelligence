"""Run a local CLI test server and its client in one Linux network namespace."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from council_runtime import compatibility, opencode_probe
from council_runtime.common import RouteError


def main() -> int:
    try:
        original, = sys.argv[1:]
        namespace = os.stat("/proc/self/ns/net").st_ino
        if namespace == int(original):
            raise RouteError("Linux network isolation did not create a private namespace.")
        interfaces = {line.split(":", 1)[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]}
        if interfaces != {"lo"}:
            raise RouteError("The offline namespace contains an external network interface.")
        compatibility._NETWORK_NAMESPACE = namespace
        request = json.loads(sys.stdin.read(65537))
        if set(request) != {"command", "adapter", "profile"} or request["adapter"] != "opencode":
            raise RouteError("The Linux offline route is not supported.")
        profile = request["profile"]
        opencode_probe.run(request["command"], model=profile["model"],
                           source_mode=profile["source_mode"], web_mode=profile["web_search"])
        return 0
    except (OSError, ValueError, TypeError, KeyError, RouteError) as error:
        print("Council offline check: " + str(error)[:400])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
