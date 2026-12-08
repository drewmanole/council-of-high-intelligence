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
if kind == "antigravity":
    request = json.loads(prompt)
    assert prompt.count("\n") == 1 and request["event"] == "user"
    prompt = request["message"]["content"]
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
elif kind == "gemini":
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
    ballot = {"ranked_critiques": [{"label": label, "assessment": "Check the claim against code."} for label in ranking],
              "disagreements": [{"labels": [labels[0]], "issue": "Minority overflow claim remains unresolved",
                                 "evidence_needed": "Read src/helper.py:1 and its callers"}]}
    if behavior == "extra_fields":
        ballot.update(ranking_note="Preserve this note in the transcript.", extra={"count": 3})
    if behavior == "quoted_input":
        ballot["ranked_critiques"][0]["assessment"] = "The example quotes COUNCIL_INPUT_INCOMPLETE."
    if behavior == "legacy_ranking_repeat":
        ballot["critiques"] = ballot.pop("ranked_critiques")
        ballot["ranking"] = ranking
    text = json.dumps(ballot)
    if behavior == "legacy_ranking_repeat":
        text = text[:-1] + ', "ranking": ' + json.dumps(ranking) + '}'
    if behavior == "conflicting_ranked_critiques":
        text = text[:-1] + ', "ranked_critiques": ' + json.dumps(list(reversed(ballot["ranked_critiques"]))) + '}'
if behavior == f"incomplete_{stage}":
    text = "COUNCIL_INPUT_INCOMPLETE\nThe final line is missing."
elif behavior == "quoted_input" and stage == 1:
    text += " The example contains `COUNCIL_INPUT_INCOMPLETE` and `<truncated 12 bytes>`."
log["finished"] = time.time()
Path(log_dir).mkdir(parents=True, exist_ok=True)
(Path(log_dir) / f"{kind}-{stage}.json").write_text(json.dumps(log))
if behavior == "fail" and stage == 1:
    print("Unauthorized fake credential: " + os.environ.get("COUNCIL_PROVIDER_API_KEY", ""), file=sys.stderr)
    sys.exit(7)
if behavior == "hang" and stage == 1:
    time.sleep(30)
if kind == "opencode":
    print(json.dumps({"type": "step_start", "part": {}}))
    print(json.dumps({"type": "text", "part": {"text": text}}))
    print(json.dumps({"type": "step_finish", "part": {"reason": "stop"}}))
elif kind == "antigravity":
    conversation = f"fixture-antigravity-{stage}"
    print(json.dumps({"event": "init", "conversation_id": conversation, "init": {
        "cwd": os.getcwd(), "model": model, "agent": args[args.index("--agent") + 1],
        "permission_mode": "strict" if stage == 2 else "request-review",
        "tools": ["manage_task", "read_file", "run_command"],
    }}))
    print(json.dumps({"event": "result", "result": {
        "conversation_id": conversation, "status": "SUCCESS", "response": text, "num_turns": 1,
    }}))
    Path(os.environ["COUNCIL_FIXTURE_RECEIPT"]).write_text("fixture-policy-verified")
    print("private-provider-diagnostic", file=sys.stderr)
else:
    print(json.dumps({"response": text, "stats": {
        "models": {model: {"api": {"totalRequests": 1}}},
        "tools": {"totalCalls": 0, "byName": {}}, "files": {"totalLinesAdded": 0, "totalLinesRemoved": 0}}}))
