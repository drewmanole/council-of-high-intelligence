---
name: council
description: "Use when the user requests a model council for a code review or architecture question. Collect independent answers from configured CLI and API models, get anonymous peer rankings, and synthesize in the current Codex chat."
---

# Council for local Codex

Use the bundled runner for real, explicitly selected models. The current Codex
chat is the chairman. Understand requests and respond in the user's language
unless they ask for another language. Do not replace external participants with Codex subagents,
personas, simulated output, model aliases, a different provider, or another
authentication/billing method. This Codex protocol supersedes the upstream
persona, automatic routing and fallback instructions in other SKILL files.

## Orchestration contract

For every `$council` invocation, delegate its runner operation to exactly one
native Codex subagent. Use that subagent to launch a new collection or inspect
an existing run. The runner calls the configured external models. The subagent
is not a participant or chairman. Do not create one subagent per model.

Give the subagent the resolved skill path, configuration, task, materials and
private run path. Delegate preparation and preflight too when needed. Immediately
continue useful work in the parent chat. Do not wait for model answers or run the
foreground collection in the parent. If native delegation is unavailable, report
that limitation. Do not silently replace this workflow with a blocking run.
If no independent work remains, report pending state after the launch check.

Save the run path in the chat before delegation. Ask the subagent to send the
launch receipt as soon as `start` acknowledges its independent worker. It may
monitor saved status and send a completion notice while it remains active. Keep
the receipt and run path available for later requests. Never make the subagent's
lifetime the only owner of a collection.

The receipt confirms worker startup. Before changing the selected worktree,
its Git index, or the input materials, check `status` for `context_ready_at`.
Continue independent work while the worker prepares the context. A run that
ends before context preparation has no snapshot to preserve.

Read status at natural checkpoints or on a completion notice. Before ending the
parent turn, confirm a launch receipt or report that launch is unconfirmed. Do
not wait for the whole collection merely to end the turn. A pending collection
is not a completed Council answer. Do not promise an automatic chat reply after
the parent turn ends. On the next request, inspect the same saved run first.
Do not repeat provider calls to recover status or results.

## 1. Resolve the task and routes

Resolve `scripts/council.py` relative to this installed skill directory, normally
`~/.agents/skills/council`. Read `docs/local-codex.md` for configuration details
and `docs/opencode-contract.md`, `docs/gemini-contract.md` or
`docs/antigravity-contract.md` for the selected CLI contract.

Use an explicitly supplied configuration path, then `COUNCIL_CONFIG` if set,
otherwise `~/.config/council/config.json`. Do not execute or inherit `.council.yaml`,
repository agent settings, plugins or persona routing. Configuration is strict
JSON: participant type, executable argv, exact CLI version, model and auth source
are explicit. `openai-compatible` participants instead specify an HTTPS base URL
and an environment-variable credential. Keys must never appear in config or argv.
Use `identity_aliases` for additional names a participant can use to identify
itself.
If the user requests a subset of configured participants, use a private config
for that run. Keep the selected routes, existing limits, and at least two seats.

Have the launcher run `preflight` first. It checks the selected executable, version, local
authentication source and tool policy without calling a provider. A ready seat
can still fail during a live request. Report unavailable seats. Do not install CLIs,
log in, upgrade versions, add a paid API route or rewrite configuration implicitly.
If the user has not selected routes yet, point to the examples and ask only for
the missing selections. Never treat a fixture as a real participant.

Choose `review` or `architecture`. Use the user's question verbatim, preserving
constraints. For a diff review, resolve the repository root and the intended base
revision. `--diff HEAD` includes tracked staged and unstaged working-tree changes;
it is not a branch PR diff. Use the user-selected base or a resolved merge-base
for a branch review. Add explicitly requested untracked files to CLI snapshots
with `--include`. Pass a supplied patch and files needed by API seats with
`--material`. Check which source and materials the user has selected to send
to the configured providers.

## 2. Prepare one context and launch

Create a private run directory outside the reviewed repository. Use a new
subdirectory under `~/.local/share/council/runs/` or another private path
that Codex can write to. Write the question
to `question.txt` and any compact requirements or supplied patch to UTF-8 material
files. Use the same prepared context for every participant. Include source excerpts
needed by API seats: they cannot explore the repository and receive only the
initial materials. CLI seats may read/search the frozen tracked-file snapshot.
The desktop session needs read access to the selected credential source, write
access to temporary files and run results, and network access to the selected
provider routes. Antigravity also needs write access to its dedicated profile.
If the session blocks an operation, report the blocked check or request for the
affected seat.

The launcher uses `start`. This command returns after the worker acknowledges
startup. The worker owns collection, checkpoints and completion. The existing
`run` command remains available for explicit manual foreground use.

Example launcher commands (substitute the actual resolved paths):

```bash
python3 "$SKILL_DIR/scripts/council.py" preflight --config "$COUNCIL_CONFIG"
python3 "$SKILL_DIR/scripts/council.py" start \
  --config "$COUNCIL_CONFIG" --mode review \
  --repo "$REPO_ROOT" --diff HEAD \
  --question-file "$RUN_PARENT/question.txt" \
  --material "$RUN_PARENT/requirements.txt" \
  --output "$RUN_PARENT/results"
```

For architecture use `--mode architecture`, omit `--diff`, and provide requirements
with `--material`. `--repo` is optional for architecture. Omit nonexistent optional
material arguments. The output directory must be new; never overwrite a prior run.

Inspect a saved run without contacting providers:

```bash
python3 "$SKILL_DIR/scripts/council.py" status --run-dir "$RUN_PARENT/results"
python3 "$SKILL_DIR/scripts/council.py" results --run-dir "$RUN_PARENT/results"
```

Use saved state to distinguish running, completed and interrupted work. Preserve
independent answers and partial reviews after failures. An unavailable worker is
not proof of completion. Do not restart it or switch routes without a new request.
See the [local guide](docs/local-codex.md) for host limits and status semantics.

`start` returns `0` after acknowledgement, `2` when startup is unconfirmed, and
`1` for a validation error or a worker failure found before it returns.
An unconfirmed or interrupted launch can still have a live worker. Keep the
same run path and inspect it again if status is unavailable. Do not launch a
duplicate. `status` and `results` return `0` when their saved data is readable.
Use the JSON state to decide whether collection succeeded.

If the user asks to stop a run, have the subagent call
`stop --run-dir <path>` on that saved run. Then check `status` to see whether
the worker has stopped. Keep the saved answers and reviews.

The runner performs these stages:

1. Freeze one initial package and dispatch every available configured model in
   parallel. CLI tools are restricted to reading/searching; shell, editing,
   delegation, MCP and plugins are denied. API seats have no tools.
2. Start fresh processes/requests for the successful seats only. Supply the same
   question and initial materials plus anonymized, shuffled answers. All tools
   are denied and the repository snapshot is absent. Keep the private label map
   out of peer prompts. Accept only complete, valid rankings and full critiques.
   If the peer prompt exceeds the context limit, retain the independent answers
   and report the reason. Publish aggregate ranks only with two or more valid
   ballots.
3. Hand structured results to this chat. No separate paid chairman is dispatched.

Anti-conformity directive: evaluate evidence, not repeated assertions. Preserve
plausible minority findings. The runner records exact ranks and disagreements;
do not turn preference rankings into correctness votes.

The foreground `run` command returns `0` for a complete collection, `2` for a partial
collection or insufficient quorum, `3` if all participants fail, and `1` for a
configuration or input error. For `2`, use the saved results and identify the
missing evidence. For `3`, report the failures. Start a new run only if the user
requests it.

Antigravity uses a dedicated CLI profile. If a user selects this route, use the
explicit model and profile in the configuration. Report a missing login or a
quota error with the other seat results. The scope of the first round is the
prepared snapshot. A managed hook blocks tool execution in peer review. See
[Antigravity setup](docs/local-codex.md#antigravity-cli).

## 3. Inspect evidence and synthesize as chairman

Read the available artifacts for the saved run. If the worker has stopped and
`pipeline_status` is `awaiting_chairman`, inspect `run.json`, `report.md`,
`initial-context.txt` and `chairman.md`. For a user-stopped run, synthesize only
on request. If no answer was saved, report the saved failure or interruption.
If worker liveness is unknown, report the saved status and wait for confirmation
before finalizing. If stage 3 is complete, use the saved synthesis.

The parent Codex performs verification and synthesis in the current chat.
Inspect every saved answer and peer review. Session metadata includes per-stage
route, timeout or failure status, input hash, label mapping, valid ballot count
and ranking spread. Some adapters retain subprocess output. Antigravity keeps
only the parsed answer and safe diagnostics.
Distinguish the configured route, the CLI's request telemetry and a model ID
reported by the API; none independently attests the provider's internal execution.

For reviews, check every important candidate finding against the actual code,
callers and relevant tests. Include findings raised by just one model regardless
of rank. Use read/grep/glob; do not modify the repository. Compare relevant source
files with the saved snapshot hashes and disclose changes since collection.
Distinguish a defect, a hypothesis and a dismissed claim. Never claim an executed
test based only on a model's output. Run a test only if it is separately authorized
and appropriate for the user's review task.

Answer in the user's language. Include these items:

- Actual participants/routes and complete, partial, or insufficient-quorum status.
- Confirmed findings with severity, path/lines and concrete failure conditions,
  or an architecture recommendation with assumptions and tradeoffs.
- Important dismissed/unverified claims with evidence and remaining disagreements.
- Aggregate ranks and valid ballot counts as advisory information.
- For architecture, acceptable compromises, kill criteria and one concrete next step.
- A link to the transcript showing each answer, critique, ranking and error.

Write the synthesis and verification data to a new private input directory
outside `results` for this attempt. Write the verification data as an array
(empty only when no important candidate findings exist). Each finding must
have exactly `finding`, `sources` (participant IDs or `chairman` for a finding
from the current Codex chat), `status` (`confirmed`,
`dismissed`, `unverified`) and `evidence` (code locations and reasoning or the reason
verification was impossible). Keep unverified findings visible. Have the
subagent record stage 3 for the saved run with this command.

```bash
python3 "$SKILL_DIR/scripts/council.py" finalize \
  --run-dir "$RUN_PARENT/results" \
  --synthesis-file "$FINALIZE_INPUT/synthesis.md" \
  --verification-file "$FINALIZE_INPUT/verification.json"
```

Return the synthesis in the current chat. A run with
`pipeline_status: awaiting_chairman` still needs stage 3. The `finalize` command
returns `0` when it saves the synthesis and verification to the run directory.
Read the saved result if another call has already completed stage 3. The
collection status continues to show the results of stages 1 and 2.

## Scope of this distribution

This executable Codex path supports the Karpathy three-stage protocol only.
Legacy `--quick`, `--duo`, `--triad`, `--profile`, weighted STANCE votes and persona
modes remain in the upstream files for other hosts. Do not silently translate
those flags into this runtime or apply their simulation/fallback rules here.
