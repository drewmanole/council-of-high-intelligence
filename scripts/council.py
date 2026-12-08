#!/usr/bin/env python3
"""Local Council entry point; no third-party Python dependencies."""

import argparse
import json
import os
import sys
from pathlib import Path

from council_runtime.common import RouteError, write_private
from council_runtime.config import load_config, load_session_config
from council_runtime.context import absolute_source
from council_runtime.preflight import preflight
from council_runtime.jobs import collection_exit_code, read_results, read_status, request_stop, run_worker, start_job
from council_runtime.runner import finalize, run_council
from council_runtime.synthesis import saved_sources
from council_runtime.timeouts import extend_timeout


def main() -> int:
    if sys.version_info < (3, 11):
        sys.exit("Council requires Python 3.11 or newer")
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("run", "collect answers and reviews in this process"),
                            ("start", "start a detached collection worker and return its receipt")):
        run = commands.add_parser(name, help=help_text)
        run.add_argument("--timeout-seconds", type=float, help="per-request limit for every model in this run")
        run.add_argument("--auto-timeout", action=argparse.BooleanOptionalAction, default=None,
                         help="enable or disable automatic request budgets")
        run.add_argument("--max-extensions", type=int,
                         help="maximum automatic budget increases per round")
        run.add_argument("--config", type=Path, required=True)
        run.add_argument("--session-config", type=Path, help="configuration changes for this run only")
        run.add_argument("--mode", choices=("review", "architecture"), required=True)
        run.add_argument("--question-file", type=Path, required=True)
        run.add_argument("--repo", type=Path)
        run.add_argument("--diff", metavar="BASE", help="review tracked working-tree differences from this commit")
        run.add_argument("--material", type=Path, action="append", default=[], help="UTF-8 context file; repeatable")
        run.add_argument("--source-file", type=Path, action="append", default=[],
                         help="selected UTF-8 file for read-only access in both rounds; repeatable")
        run.add_argument("--include", action="append", default=[], help="add an untracked file to CLI snapshots; repeatable")
        run.add_argument("--output", type=Path, required=True, help="new private run directory; must not already exist")
    for name, help_text in (("status", "read saved status without provider calls"),
                            ("results", "read saved results without provider calls"),
                            ("stop", "request cancellation of a detached collection")):
        saved = commands.add_parser(name, help=help_text)
        saved.add_argument("--run-dir", type=Path, required=True)
    extend = commands.add_parser("extend", help="increase request limits for an active collection")
    extend.add_argument("--run-dir", type=Path, required=True)
    change = extend.add_mutually_exclusive_group(required=True)
    change.add_argument("--timeout-seconds", type=float, help="new full limit from each request start")
    change.add_argument("--add-seconds", type=float, help="seconds to add to each current limit")
    worker = commands.add_parser("_worker", help="internal detached worker; use start")
    worker.add_argument("--run-dir", type=Path, required=True)
    worker.add_argument("--lock-fd", type=int, required=True)
    worker.add_argument("--launch-sha256", required=True)
    validate = commands.add_parser("validate-config", help="check schema and audited contract, without invoking providers")
    validate.add_argument("--config", type=Path, required=True)
    check = commands.add_parser("preflight", help="check local participant readiness without provider calls")
    check.add_argument("--timeout-seconds", type=float, help="per-request limit for every model in this run")
    check.add_argument("--auto-timeout", action=argparse.BooleanOptionalAction, default=None,
                       help="enable or disable automatic request budgets")
    check.add_argument("--max-extensions", type=int,
                       help="maximum automatic budget increases per round")
    check.add_argument("--mode", choices=("review", "architecture"), default="architecture",
                       help="select the history group; default: architecture")
    check.add_argument("--config", type=Path, required=True)
    check.add_argument("--session-config", type=Path, help="configuration changes for this run only")
    login = commands.add_parser("agy-login", help="sign in to a dedicated Antigravity profile")
    login.add_argument("--profile", type=Path, required=True)
    login.add_argument("--command", dest="agy_command", required=True, help="path to the verified agy executable")
    login.add_argument("--list-models", action="store_true", help="list models for this profile without sending a prompt")
    agy_profile = commands.add_parser("agy-profile", help="maintain a dedicated Antigravity profile")
    profile_commands = agy_profile.add_subparsers(dest="profile_command", required=True)
    refresh = profile_commands.add_parser("refresh", help="update managed files and keep the current Google sign-in")
    refresh.add_argument("--profile", type=Path, required=True)
    sources = commands.add_parser("synthesis-sources", help="export saved synthesis sources without provider calls")
    sources.add_argument("--run-dir", type=Path, required=True)
    sources.add_argument("--output-file", type=Path, required=True)
    finish = commands.add_parser("finalize", help="record the current Codex chat's synthesis and verification")
    finish.add_argument("--run-dir", type=Path, required=True)
    finish.add_argument("--synthesis-file", type=Path, required=True)
    finish.add_argument("--verification-file", type=Path, required=True)
    finish.add_argument("--coverage-file", type=Path, required=True)
    finish.add_argument("--fidelity-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "agy-login":
            from council_runtime.antigravity_profile import login as agy_login

            return agy_login(args.profile, args.agy_command, list_models=args.list_models)
        if args.command == "agy-profile":
            from council_runtime.antigravity_profile import PROFILE_VERSION, refresh_profile

            home = refresh_profile(args.profile)
            print(json.dumps({"status": "ready", "profile": str(home), "version": PROFILE_VERSION}))
            return 0
        if args.command == "extend":
            result = extend_timeout(args.run_dir, timeout_seconds=args.timeout_seconds, add_seconds=args.add_seconds)
            print(json.dumps(result))
            return 0
        if args.command == "_worker":
            return run_worker(args.run_dir.resolve(), args.lock_fd, args.launch_sha256)
        if args.command in ("status", "results", "stop"):
            operation = {"status": read_status, "results": read_results, "stop": request_stop}[args.command]
            print(json.dumps(operation(args.run_dir.resolve())))
            return 0
        if args.command == "validate-config":
            config = load_config(args.config)
            print(json.dumps({"status": "valid", "participants": len(config["participants"]), "provider_calls": 0}))
            return 0
        if args.command == "preflight":
            config, session = (load_session_config(args.config, args.session_config) if args.session_config
                               else (load_config(args.config), None))
            result = preflight(config, timeout_override=args.timeout_seconds,
                               auto_override=args.auto_timeout, max_extensions_override=args.max_extensions,
                               mode=args.mode, session_overrides=session)
            print(json.dumps(result))
            return 0 if result["status"] == "ready" else 2
        if args.command == "synthesis-sources":
            output = args.run_dir.resolve()
            result = json.loads((output / "run.json").read_text(encoding="utf-8"))
            bundle = saved_sources(output, result)
            destination = args.output_file.resolve()
            if destination == output or output in destination.parents or destination.exists():
                raise RouteError("Export synthesis sources to a new file outside the saved run.")
            write_private(destination, json.dumps(bundle, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps({"collection_sha256": bundle["collection_sha256"],
                              "source_ids": [row["id"] for row in bundle["sources"]], "path": str(destination)}))
            return 0
        if args.command == "finalize":
            run_dir = args.run_dir.resolve()
            if (run_dir / "job.json").exists():
                status = read_status(run_dir)
                if status["worker_alive"] is not False or status["job_status"] in ("starting", "running"):
                    raise RouteError("The detached collection is still active or its completion is unconfirmed.")
            result = finalize(run_dir, args.synthesis_file.resolve(), args.verification_file.resolve(),
                              args.coverage_file.resolve(), args.fidelity_file.resolve())
        else:
            config, session = (load_session_config(args.config, args.session_config) if args.session_config
                               else (load_config(args.config), None))
            collect = start_job if args.command == "start" else run_council
            result = collect(
                config, question=args.question_file.read_text(encoding="utf-8"), mode=args.mode,
                repo=args.repo.resolve() if args.repo else None, materials=[p.resolve() for p in args.material],
                source_paths=[absolute_source(path) for path in args.source_file],
                diff_ref=args.diff, include=args.include, output=args.output.resolve(), timeout_override=args.timeout_seconds,
                auto_override=args.auto_timeout, max_extensions_override=args.max_extensions,
                session_overrides=session,
            )
        if args.command == "start":
            print(json.dumps(result))
            return result["start_exit_code"]
        print(json.dumps({"status": result["status"], "pipeline_status": result["pipeline_status"],
                          "chairman": result["chairman"]["status"], "counts": result["counts"]}))
        if args.command == "finalize":
            return 0
        return collection_exit_code(result)
    except (RouteError, OSError, ValueError, TypeError) as exc:
        print(f"Council error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Council interrupted; inspect any checkpoint in the run directory", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
