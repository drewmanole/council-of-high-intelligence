---
name: council
description: "Run the Council of High Intelligence in local Codex for diff reviews and architecture questions using explicitly configured OpenCode/Venice, Google Gemini CLI, and context-only API models. Collect independent answers, fresh anonymous peer rankings, and synthesize in this chat."
---

# Council for local Codex

Use the bundled runner for real, explicitly selected models. The current Codex
chat is the chairman. Do not replace external participants with Codex subagents,
personas, simulated output, model aliases, a different provider, or another
authentication/billing method. This Codex protocol supersedes the upstream
persona, automatic routing and fallback instructions in other SKILL files.

## 1. Resolve the task and routes

Resolve `scripts/council.py` relative to this installed skill directory, normally
`~/.agents/skills/council`. Read `docs/local-codex.md` for configuration details
and `docs/opencode-contract.md` / `docs/gemini-contract.md` for exact CLI contracts.

Use an explicitly supplied configuration path, then `COUNCIL_CONFIG` if set,
otherwise `~/.config/council/config.json`. Do not execute or inherit `.council.yaml`,
repository agent settings, plugins or persona routing. Configuration is strict
JSON: participant type, executable argv, exact CLI version, model and auth source
are explicit. `openai-compatible` participants instead specify an HTTPS base URL
and an environment-variable credential. Keys must never appear in config or argv.

Run `validate-config` first. If a required executable, auth source, version or
tool policy is unavailable, report that participant's error. Do not install CLIs,
log in, upgrade versions, add a paid API route or rewrite configuration implicitly.
If the user has not selected routes yet, point to the examples and ask only for
the missing selections. Never treat a fixture as a real participant.

Choose `review` or `architecture`. Use the user's question verbatim, preserving
constraints. For a diff review, resolve the repository root and the intended base
revision. `--diff HEAD` includes tracked staged and unstaged working-tree changes;
it is not a branch PR diff. Use the user-selected base or a resolved merge-base
for a branch review. Add explicitly requested untracked files with `--include`.
Do not discard a supplied patch: pass it with `--material`.

## 2. Prepare one context and run

Create a private run parent outside the reviewed repository. Write the question
to `question.txt` and any compact requirements or supplied patch to UTF-8 material
files. Use the same prepared context for every participant. Include source excerpts
needed by API seats: they cannot explore the repository and receive only the
initial materials. CLI seats may read/search the frozen tracked-file snapshot.

Example shell commands (substitute the actual resolved paths):

```bash
python3 "$SKILL_DIR/scripts/council.py" validate-config --config "$COUNCIL_CONFIG"
python3 "$SKILL_DIR/scripts/council.py" run \
  --config "$COUNCIL_CONFIG" --mode review \
  --repo "$REPO_ROOT" --diff HEAD \
  --question-file "$RUN_PARENT/question.txt" \
  --material "$RUN_PARENT/requirements.txt" \
  --output "$RUN_PARENT/results"
```

For architecture use `--mode architecture`, omit `--diff`, and provide requirements
with `--material`. `--repo` is optional for architecture. Omit nonexistent optional
material arguments. The output directory must be new; never overwrite a prior run.

The runner performs these stages:

1. Freeze one initial package and dispatch every available configured model in
   parallel. CLI tools are restricted to reading/searching; shell, editing,
   delegation, MCP and plugins are denied. API seats have no tools.
2. Start fresh processes/requests for the successful seats only. Supply the same
   question and initial materials plus anonymized, shuffled answers. All tools
   are denied and the repository snapshot is absent. Keep the private label map
   out of peer prompts. Accept only complete, valid rankings and full critiques.
3. Hand structured results to this chat. No separate paid chairman is dispatched.

Anti-conformity directive: evaluate evidence, not repeated assertions. Preserve
plausible minority findings. The runner records exact ranks and disagreements;
do not turn preference rankings into correctness votes.

Exit codes: `0` complete collection (chairman still pending), `2` partial collection
or insufficient quorum, `3` all participants failed, `1` configuration/input error.
For `2`, continue from the actual results and disclose the missing evidence.
For `3`, report failures without inventing a council answer. Do not rerun a failed
seat or repair an invalid ranking unless the user explicitly requests a new run.

## 3. Inspect evidence and synthesize as chairman

Read `results/run.json`, `report.md`, `initial-context.txt` and `chairman.md`.
Inspect every independent answer and peer review, not only the highest-ranked
answer. Session metadata includes per-stage route, stdout, stderr, timeout or
failure status, input hash, label mapping, valid ballot count and ranking spread.
Distinguish the configured route, the CLI's request telemetry and a model ID
reported by the API; none independently attests the provider's internal execution.

For reviews, check every important candidate finding against the actual code,
callers and relevant tests. Include findings raised by just one model regardless
of rank. Use read/grep/glob; do not modify the repository. Compare relevant source
files with the saved snapshot hashes and disclose changes since collection.
Distinguish a defect, a hypothesis and a dismissed claim. Never claim an executed
test based only on a model's output. Run a test only if it is separately authorized
and appropriate for the user's review task.

Produce a concise answer in the user's language with:

- Actual participants/routes and complete, partial, or insufficient-quorum status.
- Confirmed findings with severity, path/lines and concrete failure conditions,
  or an architecture recommendation with assumptions and tradeoffs.
- Important dismissed/unverified claims with evidence and remaining disagreements.
- Aggregate ranks and valid ballot counts as advisory information.
- For architecture, acceptable compromises, kill criteria and one concrete next step.
- A link to the transcript showing each answer, critique, ranking and error.

Write the synthesis to `results/final.md`. Write `results/verification.json` as an
array (empty only when no important candidate findings exist). Each finding must
have exactly `finding`, `sources` (participant IDs), `status` (`confirmed`,
`dismissed`, `unverified`) and `evidence` (code locations and reasoning or the reason
verification was impossible). Keep unverified findings visible. Then record stage 3:

```bash
python3 "$SKILL_DIR/scripts/council.py" finalize \
  --run-dir "$RUN_PARENT/results" \
  --synthesis-file "$RUN_PARENT/results/final.md" \
  --verification-file "$RUN_PARENT/results/verification.json"
```

Return the synthesis in the current chat. A run marked `awaiting_codex` is not yet
a completed three-stage council. Finalization records the chairman's work; it
does not mechanically prove that every human-language claim was verified.

## Scope of this distribution

This executable Codex path supports the Karpathy three-stage protocol only.
Legacy `--quick`, `--duo`, `--triad`, `--profile`, weighted STANCE votes and persona
modes remain in the upstream files for other hosts. Do not silently translate
those flags into this runtime or apply their simulation/fallback rules here.
