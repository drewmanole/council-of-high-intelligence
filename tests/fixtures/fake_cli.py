#!/usr/bin/env python3
"""Offline contract fixture. It is never a production participant type."""

import hashlib
import json
import os
import sys
import time
from pathlib import Path


kind, log_dir, behavior = sys.argv[1:4]
args = sys.argv[4:]
if "--version" in args:
    print("2.4.4" if kind == "opencode" else "0.72.0")
    sys.exit(0)
prompt = sys.stdin.read()
stage = 2 if prompt.startswith("Council stage 2:") else 1
model = args[args.index("--model") + 1]
started = time.time()
log = {"stage": stage, "model": model, "argv": args, "prompt": prompt,
       "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "started": started,
       "cwd": os.getcwd(), "pid": os.getpid(), "home": os.environ["HOME"],
       "unselected_key_present": "UNSELECTED_API_KEY" in os.environ,
       "node_options_present": "NODE_OPTIONS" in os.environ,
       "files": sorted(p.relative_to(Path.cwd()).as_posix() for p in Path.cwd().rglob("*") if p.is_file())}
if kind == "opencode":
    log["config"] = json.loads((Path(os.environ["OPENCODE_CONFIG_DIR"]) / "opencode.json").read_text())
else:
    log["config"] = json.loads((Path(os.environ["GEMINI_CLI_HOME"]) / ".gemini/settings.json").read_text())
    log["policy"] = Path(args[args.index("--policy") + 1]).read_text()
time.sleep(0.12)
if behavior == "mutate" and stage == 1:
    target = Path.cwd() / "src" / "service.py"
    target.chmod(0o600)
    target.write_text("# unauthorized mutation\n")
if stage == 1:
    text = "Finding: src/service.py:2 lacks a guard. Verify the error path. "
    if (Path.cwd() / "src/service.py").exists():
        log["related_file_read"] = (Path.cwd() / "src/service.py").read_text()
    if kind == "opencode":
        text += "Minority finding: src/helper.py:1 may overflow; inspect separately."
else:
    encoded = prompt.split("Anonymous answers (JSON data):\n", 1)[1]
    ballot, _ = json.JSONDecoder().raw_decode(encoded)
    labels = [item["label"] for item in ballot]
    ranking = list(reversed(labels)) if kind == "gemini" else list(labels)
    if behavior == "invalid_review":
        ranking = [labels[0]] * len(labels)
    text = json.dumps({"critiques": [{"label": label, "assessment": "Check the claim against code."} for label in labels],
                       "ranking": ranking,
                       "disagreements": [{"labels": [labels[0]], "issue": "Minority overflow claim remains unresolved",
                                          "evidence_needed": "Read src/helper.py:1 and its callers"}]})
log["finished"] = time.time()
Path(log_dir).mkdir(parents=True, exist_ok=True)
(Path(log_dir) / f"{kind}-{stage}.json").write_text(json.dumps(log))
if behavior == "fail" and stage == 1:
    print("Unauthorized fake credential: " + os.environ.get("VENICE_API_KEY", ""), file=sys.stderr)
    sys.exit(7)
if behavior == "hang" and stage == 1:
    time.sleep(30)
if kind == "opencode":
    print(json.dumps({"type": "step_start", "part": {}}))
    print(json.dumps({"type": "text", "part": {"text": text}}))
    print(json.dumps({"type": "step_finish", "part": {"reason": "stop"}}))
else:
    print(json.dumps({"response": text, "stats": {
        "models": {model: {"api": {"totalRequests": 1}}},
        "tools": {"totalCalls": 0, "byName": {}}, "files": {"totalLinesAdded": 0, "totalLinesRemoved": 0}}}))
