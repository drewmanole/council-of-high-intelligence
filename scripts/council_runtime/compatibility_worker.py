"""Run a local CLI test server and its client in one Linux network namespace."""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from council_runtime import compatibility
from council_runtime.common import RouteError


PROBE_MODULES = {"opencode": "opencode_probe", "gemini": "gemini_probe",
                 "antigravity": "antigravity_probe"}


def run_probe(request: dict) -> None:
    if not isinstance(request, dict) or set(request) != {"command", "adapter", "profile"}:
        raise RouteError("The offline check request is invalid.")
    adapter = request["adapter"]
    if not isinstance(adapter, str) or adapter not in PROBE_MODULES:
        raise RouteError("The Linux offline route is not supported.")
    command, profile = request["command"], request["profile"]
    if not isinstance(command, list) or not command or not all(isinstance(value, str) and value for value in command):
        raise RouteError("The offline CLI command is invalid.")
    if not isinstance(profile, dict) or set(profile) != {"model", "source_mode", "web_search"}:
        raise RouteError("The offline check profile is invalid.")
    if not isinstance(profile["model"], str) or not profile["model"] or any(
            type(profile[field]) is not bool for field in ("source_mode", "web_search")):
        raise RouteError("The offline model and tool modes are invalid.")
    probe = importlib.import_module("council_runtime." + PROBE_MODULES[adapter])
    probe.run(command, model=profile["model"], source_mode=profile["source_mode"], web_mode=profile["web_search"])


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
        run_probe(request)
        return 0
    except (OSError, ValueError, TypeError, KeyError, RouteError) as error:
        print("Council offline check: " + str(error)[:400])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
