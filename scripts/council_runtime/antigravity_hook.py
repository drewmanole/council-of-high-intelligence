"""Read and enforce the policy for one Antigravity call."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path, PurePosixPath


POLICY_ENV = "COUNCIL_AGY_POLICY"
NONCE_ENV = "COUNCIL_AGY_POLICY_NONCE"
WEB_SEARCH_ENV = "COUNCIL_AGY_WEB_SEARCH"
WEB_TOOLS = frozenset({"search_web"})
SOURCE_FINGERPRINT_ENV = "COUNCIL_AGY_SOURCE_FINGERPRINT"
TOOL_DENIED_REASON = "Council denied this tool call."
_MAX_HOOK_INPUT = 4 * 1024 * 1024


def source_fingerprint(files: dict[str, str]) -> str:
    if not isinstance(files, dict) or not files:
        raise ValueError("The source list is empty")
    paths = set()
    for source_id, name in files.items():
        if not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", source_id):
            raise ValueError("Invalid source ID")
        if not isinstance(name, str) or not name or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("Invalid source path")
        path = PurePosixPath(name)
        if path.is_absolute() or not path.parts or ".." in path.parts or path.as_posix() != name or name in paths:
            raise ValueError("Invalid source path")
        paths.add(name)
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _policy(event: dict) -> tuple[dict, Path, dict]:
    policy_file = Path(os.environ[POLICY_ENV])
    policy = json.loads(policy_file.read_text(encoding="utf-8"))
    if (type(policy["version"]) is not int or policy["version"] not in (1, 2, 3)
            or type(policy["stage"]) is not int or policy["stage"] not in (1, 2)
            or not policy["nonce"] or policy["nonce"] != os.environ[NONCE_ENV]):
        raise ValueError("Invalid policy")
    expected = {"version", "stage", "workspace", "nonce"}
    source_hash = os.environ.get(SOURCE_FINGERPRINT_ENV)
    if policy["version"] == 3:
        expected.add("web_search")
        if policy.get("web_search") is not True or os.environ.get(WEB_SEARCH_ENV) != "true":
            raise ValueError("Invalid web policy")
    elif WEB_SEARCH_ENV in os.environ:
        raise ValueError("Missing web policy")
    if policy["version"] == 2 or "source_files" in policy:
        expected.add("source_files")
        if not source_hash or source_fingerprint(policy["source_files"]) != source_hash:
            raise ValueError("Invalid source fingerprint")
    elif source_hash is not None:
        raise ValueError("Missing source policy")
    if set(policy) != expected:
        raise ValueError("Invalid policy fields")
    workspace = Path(policy["workspace"]).resolve(strict=True)
    if (Path(event["cwd"]).resolve(strict=True) != workspace
            or {Path(path).resolve(strict=True) for path in event["workspacePaths"]} != {workspace}):
        raise ValueError("Invalid workspace")
    session = event["conversationId"]
    if not isinstance(session, str) or not session or len(session) > 128:
        raise ValueError("Invalid conversation ID")
    receipt = {"nonce": policy["nonce"], "stage": policy["stage"],
               "workspace": str(workspace), "conversation_id": session}
    if policy.get("web_search"):
        receipt["web_search"] = True
    if source_hash is not None:
        receipt["source_files_sha256"] = source_hash
    return policy, policy_file.with_name("invocation.json"), receipt


def _confirm_invocation(path: Path, receipt: dict) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if path.is_symlink() or json.loads(path.read_text(encoding="utf-8")) != receipt:
            raise ValueError("Invalid invocation receipt") from None
        return
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(receipt, stream)


def _read_path(policy: dict, call: dict) -> Path:
    files = policy.get("source_files")
    if (policy["stage"] != 1 and files is None) or call["name"] != "read_file":
        raise ValueError("Tool is unavailable in this stage")
    arguments = call["args"]
    supplied = arguments["Path"]
    if not isinstance(supplied, str) or not supplied:
        raise ValueError("Invalid file path")
    workspace = Path(policy["workspace"])
    requested = workspace / supplied
    path = requested.resolve(strict=True)
    relative = path.relative_to(workspace)
    if files is not None and (requested != path or relative.as_posix() not in files.values()):
        raise ValueError("File is outside the selected sources")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("File is not in the snapshot")
    return path


def _handle(event: dict, expected_event: str) -> dict:
    if event["hookEventName"] != expected_event:
        raise ValueError("Unexpected hook event")
    policy, receipt_file, receipt = _policy(event)
    if expected_event == "PreInvocation":
        _confirm_invocation(receipt_file, receipt)
        return {}
    if receipt_file.is_symlink() or json.loads(receipt_file.read_text(encoding="utf-8")) != receipt:
        raise ValueError("Invalid invocation receipt")
    if policy.get("web_search") and event["toolCall"]["name"] in WEB_TOOLS:
        return {"decision": "allow"}
    return {"decision": "allow", "overwrite": {"Path": str(_read_path(policy, event["toolCall"]))}}


def main() -> None:
    expected_event = sys.argv[1]
    try:
        raw = sys.stdin.buffer.read(_MAX_HOOK_INPUT + 1)
        if len(raw) > _MAX_HOOK_INPUT:
            raise ValueError("Hook input exceeds the limit")
        result = _handle(json.loads(raw), expected_event)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        if expected_event == "PreInvocation":
            result = {"terminationBehavior": "terminate", "injectSteps": [
                {"errorMessage": {"userMessage": "The Council tool policy is unavailable."}}
            ]}
        else:
            result = {"decision": "deny", "reason": TOOL_DENIED_REASON}
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
