# Local Codex guide

## Scope and requirements

Use one `council` skill in the local Codex desktop app to review a diff, ask an
architecture question, or compare options against supplied sources. One native
subagent launches the Python collection
worker. A separate native Codex subagent checks the final synthesis against
all saved sources. This reviewer does not call provider models. By default, the
parent Codex waits for collection and the required fidelity check, then returns
the saved synthesis in the same turn. Ask to run in the background to return to
the result later. See [the synthesis contract](synthesis-contract.md).

Requirements: Python 3.11+, Git, and the explicitly selected provider CLIs.
Background `start` also requires POSIX process sessions and advisory file locks.
All CLI routes use local contract checks instead of exact version gates.
OpenCode, Gemini and Antigravity checks support macOS network isolation and
Linux bubblewrap (`bwrap`). Codex checks require macOS arm64 and a valid
OpenAI signature. On macOS, Antigravity requires a valid Google signature.
On Linux, the user must trust the selected executable. A behavior check does
not establish who published a program.
Council does not install or upgrade these tools.
Set each model ID in the participant configuration. The runtime checks the
selected ID against the CLI catalog or response metadata where available.
See [the Google contract](gemini-contract.md) for its routing configuration.

The original contract checks used fixtures on macOS. New background-worker
checks use fixtures on Linux. Neither establishes Codex Desktop integration or
live provider access. See [validation](validation.md) for the earlier probes and
the validation limits below.

## Package setup

Extract the skill ZIP to a private directory. Its `council` folder contains
`SKILL.md`, the Python runner, the examples, and the license. Open Terminal
in that folder. Run this check before you select any models:

```bash
python3 scripts/council.py --help
```

To make the skill available in Codex, install the checked `council` folder with
your skill manager. Select `council` in the Codex skill list or enter `$council`
in a local project chat. [OpenAI skill locations](https://learn.chatgpt.com/docs/build-skills).

### Known Skillshare installation block

Skillshare 0.37.0 reports `subprocess.Popen` at `HIGH` in the shared process
runner and the background worker launcher. Both calls pass an argument list
with `shell=False`. Keep the strict audit at `HIGH`. Install only after
`skillshare-checked` scans all files and accepts the package.

Copy one of the examples from `configs/` to `~/.config/council/config.json`.
Edit the copy before a run. For each participant, select the model and one
authentication source. Set the executable for each CLI participant.
For CLI routes, omit `version`. An existing nonempty string is
accepted for compatibility and removed from the normalized configuration.
It does not select a build, change a route, or produce a warning.
Prefer absolute executable paths if the desktop app has a different PATH from
your shell. `command -v opencode` and `command -v gemini` show shell locations.
If a participant uses another name to identify itself, add that name to its
`identity_aliases` array. For example, use `"identity_aliases": ["Model X"]`.

### Session configuration

Use `--session-config PATH` with `preflight`, `start`, or foreground `run` to
change one launch. Pass the same file to preflight and launch. For example:

```json
{
  "schema_version": 1,
  "overflow_policy": "continue_partial",
  "limits": {"max_context_bytes": 2000000, "max_prompt_bytes": null},
  "participants": [
    {"id": "seat-codex-astra", "model": "gpt-6.2-astra", "reasoning_effort": "xhigh"}
  ]
}
```

The participant ID must exist in the base file. IDs cannot repeat. The file can
contain `participants`, `limits`, and `overflow_policy`; other root fields fail.
For the same participant type, supplied fields replace the old fields. `auth`
and `provider` are atomic objects: supply the complete object to change either.
Root and participant `limits` merge by key. A new `type` replaces the whole route
and retains only its ID. Supply its model, command, auth, and other required fields.
The runtime checks the final merged configuration. Duplicate JSON keys and
non-finite numbers fail in either file before route validation.

The base file is not changed. These options affect new launches, not active runs.
The run saves private `effective-config.json` and `config-provenance.json` files.
A detached launch also saves its selected configuration and override in
`config.json` and `launch.json`. Secrets must remain in their selected credential
source. Do not put a key in either configuration file.

### OpenCode providers

The local example explicitly reads the legacy Venice API credential from
`~/.local/share/opencode/auth.json`; it never falls back to another auth source.
If your existing OpenCode 2.x setup uses SQLite instead, replace that participant's
`auth` object with your actual credential ID and database location:

```json
{
  "mode": "opencode_db",
  "path": "~/.local/share/opencode/opencode.db",
  "credential_id": "cred_REPLACE_WITH_YOUR_VENICE_CREDENTIAL_ID"
}
```

Obtain the nonsecret credential ID from your separately configured OpenCode
installation with `opencode auth list --format json`. The adapter reads only the
selected provider API-key row, with SQLite in read-only mode. OAuth adapters and
external provider plugins are not imported. Select the built-in provider and
HTTPS endpoint explicitly:

```json
{
  "provider": {
    "id": "venice",
    "package": "@opencode/ai/providers/venice",
    "base_url": "https://api.venice.ai/api/v1"
  },
  "model": "venice/kimi-k3-1-pro"
}
```

The model must have the selected provider ID prefix. The package must be a
built-in `@opencode/ai/providers/` module. Local checks verify the selected model,
endpoint, package, and required tools. Changing a provider does not change the
authentication source. Select that source separately. Existing configurations
without `provider` retain the Venice route above for compatibility.

To use a selected environment variable instead:

```json
{"mode": "env", "env": "VENICE_API_KEY"}
```

This is a deliberate configuration choice. A missing saved credential never
triggers the environment-key route automatically. See [the OpenCode contract](opencode-contract.md).

### Google CLI

The local example uses the existing Gemini OAuth credential file explicitly:

```json
{"mode": "oauth", "credentials_file": "~/.gemini/oauth_creds.json"}
```

If your existing OAuth setup requires a project, add `"project_env":
"GOOGLE_CLOUD_PROJECT"`. To deliberately choose API-key billing, use
`{"mode":"api_key","env":"GEMINI_API_KEY"}` instead. The selected environment
variable must be available to the process launched by Codex. Do not paste its
value into the config, command arguments, chat or project files.

Only the chosen credentials enter a private temporary CLI home. The adapter does
not reuse the user's settings, extensions, MCP servers, session history or hooks.
OAuth refreshes in the temporary home are not written back to the source file;
if existing credentials cease working, reauthenticate separately. There is no
browser/login or API-key fallback in the runner.

### Antigravity CLI

Use `configs/council.antigravity.example.json` for an Antigravity and OpenCode
panel. For Antigravity, select the official `agy` executable and an
absolute path for a separate Council profile. Run this command from the skill
directory and select your personal Google account in the CLI.

```bash
python3 scripts/council.py agy-login \
  --profile "$HOME/.config/council/agy-profile" \
  --command /absolute/path/to/agy
```

Set `auth.mode` to `google_subscription` and `auth.profile_home` to this
profile path. Add `--list-models` to the same command to list model slugs
for that profile. Use the slug for your selected model in `model`.
After interactive sign-in, `agy-login` checks the profile and uses `agy usage`
to check account access. This check sends no prompt. The account can still lack
access to the selected model.

To update an existing profile, refresh its policy files, or reconnect the
default keychain on macOS, run:

```bash
python3 scripts/council.py agy-profile refresh \
  --profile "$HOME/.config/council/agy-profile"
```

Before the first update of a version 1 profile, close all `agy` sessions and
stop Council runs that use that profile. Later versions use a profile lock.
If the profile is busy, finish those sessions before you refresh it. Repeat the
refresh if an interruption left the last update incomplete. The command updates
Council's managed files and retains the existing account and settings.

On macOS, `agy-login` and `agy-profile refresh` link the profile's
`Library/Keychains/login.keychain-db` to the user's default keychain.
Credentials stay in the existing keychain. Council checks that macOS can
find that keychain from the isolated profile. It checks this during
`preflight` and before a model call. If the check fails, the Antigravity
route is unavailable. Other participants can still run. Linux uses the
existing profile setup.

The local `preflight` checks the executable and managed profile. The CLI
reports model access and quota failures during collection. Council sets
`useG1Credits` to `false` and uses account sign-in.

The adapter permits reads inside the copied snapshot. With web search disabled, normal peer
review blocks all tool calls. In selected-file mode, both rounds allow local reads
of the listed snapshot files. Web-enabled routes can search and read public
pages in both rounds. Antigravity can still show other built-in tools
to the model. See
[the Antigravity contract](antigravity-contract.md) for the checks and limits.

### Codex CLI participant

On macOS arm64, the verified Codex CLI can use an existing ChatGPT sign-in.
Add this participant to the list:

```json
{
  "id": "seat-codex-astra",
  "type": "codex_exec",
  "command": ["/opt/homebrew/bin/codex"],
  "model": "gpt-6.2-astra",
  "reasoning_effort": "high",
  "auth": {"mode": "chatgpt_file", "path": "~/.codex/auth.json"}
}
```

Council copies the executable and verifies its OpenAI signature. It records the
actual version and SHA-256 instead of requiring a checksum from a fixed list.
It resolves the native executable in a global npm installation. A selected
signed CLI application bundle uses the same checks. Local protocol and tool
checks must pass before Council reads the selected login file.
The file must contain a current ChatGPT sign-in. Council gives the CLI a
temporary copy of the required login data without a refresh token. It removes
the copy when the call ends. Refresh the sign-in in Codex if it expires.

Both rounds use a new app-server session with shell access disabled.
Native live web search is available when `web_search` is enabled.
Supply inline source excerpts with `--material`. In selected-file mode,
Council exposes `read_material` for selected local files to this participant. The function reads
bounded ranges from the private snapshot. Council verifies the session model,
effort, and permitted read events. Explicit Default mode prevents interactive
user questions. Some CLI builds still advertise `request_user_input`; the native
probe forces a call and requires the CLI to reject it without a user request.
Preflight checks local readiness. The model request checks account access.

The example model and effort are choices, not a fixed allowlist. Each Codex
participant must supply an explicit model ID and `reasoning_effort`. The local
app-server model list must advertise both the selected model and effort.
An unknown combination fails before a provider request. The runtime does not
replace the model or lower the effort to make a request pass.

### CLI compatibility checks

All CLI routes check the selected model and supported tool modes in both
rounds. Gemini does not gain selected-file or web modes from these checks.
Native checks use private files, test credentials and a loopback server.
They do not send materials or credentials to a provider. Web checks verify the
permitted tool contract; they do not establish public search availability.

On macOS, probes use `sandbox-exec` with external network access denied. The host
must permit this isolation. An outer sandbox can prevent it; run the local
preflight in a host-approved execution context. On Linux, OpenCode, Gemini and Antigravity start the
server and CLI together in a private bubblewrap network namespace. Missing
isolation is an environment error, not proof of CLI incompatibility. Council
does not fall back to an unrestricted probe.

Successful checks are cached in `~/.cache/council/compatibility`. The key includes
CLI content hashes, adapter code, operating system, model and required tool mode.
The cached actual version belongs to that binary. A cache hit does not execute
the CLI again. An updated CLI or adapter requires a new check. Interpreted
launchers are checked on each preparation because their dependency tree is not
covered by the native binary hash. An unavailable private cache also causes a
new check instead of skipping verification.

Preflight and run metadata include the actual version, SHA-256, compatibility
profile and cache status. Version numbers are diagnostic data, not a condition
for route selection. Before dispatch, an execution guard confirms the same
command and adapter code.
The configured model, authentication source and billing route do not change.

### Direct API participant

`configs/council.api.example.json` shows an optional `openai-compatible` participant.
Replace its `.invalid` endpoint and placeholder model with an explicitly selected
OpenAI-compatible endpoint and model ID. Choose the credential variable yourself.
No API key is supplied in the examples.

This route sends one request to `{base_url}/chat/completions` per stage. It has no
tools, repository access, browsing or automatic context expansion. Supply relevant
source excerpts and requirements with `--material`; its limited context is recorded
in every result. Redirects, retries, model switches and tool-call responses are
rejected. The response model must equal the configured ID, and `finish_reason`
must be `stop`. API gateways that substitute a different reported ID need a
deliberate adapter change; the runner does not guess equivalence.

## Use from Codex

Examples of one-skill requests:

> $council Review my working-tree diff against HEAD. Verify important findings
> against callers, including findings raised by only one participant.
>
> $council Review this branch against its merge-base with main.
>
> $council Should the payment retry worker share the ledger transaction?
> Use the attached requirements and this repository as context.
>
> $council Run this architecture review in the background.

For every `$council` invocation, the parent delegates its runner operation to
exactly one native Codex subagent. For a new collection, that subagent prepares
the common question/materials, checks routes and calls `start`. For an existing
run, it reads saved status/results. External models remain CLI or API seats in
the Python runner. They are not replaced by Codex subagents.

Record the run path before delegation. The launcher sends a receipt as soon as
the worker acknowledges startup. In the default mode, the parent keeps its turn
open and the same subagent checks status until the worker stops. Progress
updates show the stage and counts. Use a separate label for any preliminary
Codex opinion that the user explicitly requests.

In background mode, return the current status and run path after the launch
check. A later status request reads that run. A later result request waits if
collection is still active. Both modes use the same worker. Before changing
the selected worktree, its Git index, or the input materials, wait until
`status` supplies `context_ready_at`. If the host exposes no native delegation,
report the limitation.

The default configuration path is
`~/.config/council/config.json`; use `COUNCIL_CONFIG` or an explicit request to
select another path.

Use `validate-config` to check the configuration format. Use `preflight` to
also check local readiness. These commands make zero provider requests.

```bash
python3 "$HOME/.agents/skills/council/scripts/council.py" preflight \
  --config "$HOME/.config/council/config.json"
```

Preflight returns `0` when all participants are ready and `2` when one or
more participants are unavailable. A configuration error returns `1`.
Local readiness does not establish access to a provider or a model.

Codex needs permission to read the selected credential source and the review
materials. It needs permission to write temporary files and the run directory.
Live requests also need network access to the selected endpoints. Use
`~/.local/share/council/runs/<run-id>` for private run data if Codex can write
there. If it cannot, choose a writable private directory outside the reviewed
repository. Give each run a new directory.

A delegated background launch after your authorization setup:

```bash
python3 "$HOME/.agents/skills/council/scripts/council.py" start \
  --config "$HOME/.config/council/config.json" \
  --mode review --repo /absolute/path/to/repository --diff HEAD \
  --question-file /absolute/path/to/question.txt \
  --material /absolute/path/to/requirements.txt \
  --output /absolute/path/to/new-run-directory
```

`--diff HEAD` includes tracked staged and unstaged changes. For branch review,
pass the intended base commit
(usually a separately resolved merge-base). Repeat `--include relative/file`
to copy an untracked file to the CLI snapshots. Use `--material file` to supply
patches, requirements, or source excerpts to all participants. API seats only
receive the supplied materials and the prepared context. Architecture mode
accepts an optional repository and no diff.

`start` returns `0` when the worker acknowledges startup. It returns `2` if
startup is unconfirmed and `1` for a launch or preparation error found before
returning. Read `status` for preparation errors found later. An unconfirmed
launch may still be running. Do not repeat `start` automatically. Inspect the
same run path. The output directory must be new, so a second launch cannot
overwrite an earlier run.

### Read status and collect results

The launch receipt contains the run path and current state. Keep it with the
chat. The worker stores lifecycle state in `job.json` and a launch record in
`launch.json`. It uses `worker.lock` to identify an active owner. It checkpoints
collection data in the existing `run.json` and report artifacts.
`config.json` stores the selected routes and credential source references.
Credential values stay in process memory or private temporary CLI state.

`job_status` is `starting`, `running`, `finished`, `interrupted` or `failed`.
Older foreground run directories report `untracked` and `worker_alive: null`.
The receipt also reports `launch_acknowledged`, `run_id`, `run_dir`, phase,
collection status, answer and review counts, exit code, and artifact paths.
`context_ready_at` and `context_sha256` identify the prepared context.
`updated_at` shows the last saved update. A delay between updates can occur
while a provider prepares a reply. When `pipeline_status` is
`awaiting_chairman`, the saved answers are ready for the parent's verification.

```bash
python3 "$HOME/.agents/skills/council/scripts/council.py" status \
  --run-dir /absolute/path/to/run-directory
python3 "$HOME/.agents/skills/council/scripts/council.py" results \
  --run-dir /absolute/path/to/run-directory
```

These commands contact no providers. They return `0` when their saved data is
readable. Inspect JSON lifecycle state, collection status and counts to assess
progress. `results` prints the saved `run.json`. A process that disappeared is
not a completed collection. Keep its saved answers and ballots, and report the
interruption. Do not silently rerun a provider.

If the reader can confirm that the worker lock is free, it can mark an
unfinished collection as `interrupted` and save the update. It preserves
completed collections and existing answers and ballots. It never resumes model
requests. If the lock is missing or unreadable, worker liveness remains unknown.
Saved evidence is still available when the run directory permits reading it.

Use `stop --run-dir /absolute/path/to/run-directory` to request cancellation.
Then read status to confirm that the worker has stopped. The command records
the request for the selected run and preserves any results already saved.
The provider may still complete requests it already received.

Use the saved run path if startup is unconfirmed or the launcher ends early.
If the host prevents a status check, return the last saved state and run path.

For a detached run, start synthesis when `worker_alive` is `false`, the job has
a terminal status, and `pipeline_status` is `awaiting_chairman`. The parent reads
all saved answers, reviews, and failures, then verifies important claims. Export
sources with `synthesis-sources`; prepare the full synthesis, verification, and
coverage in a new private directory outside the saved run. A separate native
Codex subagent must check the exact files and write a passing fidelity review.
The runner subagent then calls `finalize` with `--synthesis-file`,
`--verification-file`, `--coverage-file`, and `--fidelity-file`. See the
[required workflow and JSON schemas](synthesis-contract.md).

Publish the saved synthesis without shortening it again. State the collection
status and counts. Two valid ballots are required for an aggregate rank. For an
interrupted run, report saved evidence and synthesize it on explicit request.
Missing reviewers and unresolved material issues leave finalization pending.
There is no chairman self-review fallback. `status` reports `fidelity_status`;
`not_recorded` does not establish a successful fidelity check.

All new finalizations require these checks, including pending runs from older
versions. Existing completed runs remain readable without migration or rewriting.

For explicit manual foreground use, replace `start` with `run`. Its existing
arguments, artifacts and collection exit codes remain supported.

### Host lifetime and notification limits

The collection worker runs independently of the launcher process. The launcher
subagent can finish without owning the remaining model calls. This protects
collection from an ordinary launcher exit on the tested POSIX host. It does not
guarantee survival after Codex Desktop closes, its sandbox is destroyed, the
machine restarts, or the operating system stops processes.

`SIGTERM` and `SIGINT` request graceful cancellation and process-group cleanup.
A hard kill such as `SIGKILL` or host teardown cannot guarantee cancellation of
provider calls already in flight. It can also leave private temporary credential
copies behind. Saved completed answers and ballots remain recoverable. Reading
status never retries an interrupted request.

Do not assume that a subagent continues after the parent's final answer. Do not
promise that a completed worker will automatically wake an idle chat. A skill
cannot establish either contract merely by instructing an agent to continue.
Keep the durable run path and check status on the next request. Do not change
host feature flags or permission settings to make a run work.

OpenAI documents [native subagent orchestration](https://learn.chatgpt.com/docs/agent-configuration/subagents).
Current upstream source sends completion messages without requesting a new
turn in the [completion watcher](https://github.com/openai/codex/blob/ea5f6b303c720e47f390f2fefa28277904957fef/codex-rs/core/src/agent/control.rs).
The separate `wake_on_agent_messages` feature can wake idle root sessions when
enabled. Its [default is false](https://github.com/openai/codex/blob/454aa73d3a2778a849a2cbb19d82b49cb87d3768/codex-rs/features/src/lib.rs),
and [wake admission](https://github.com/openai/codex/blob/454aa73d3a2778a849a2cbb19d82b49cb87d3768/codex-rs/core/src/session/turn_input.rs)
also depends on interruption state and session mode. These source observations
do not verify a particular Desktop build or its settings.

The local probe found `codex-cli 0.172.0-alpha.2` on Linux, with
`wake_on_agent_messages` reported as under development and disabled. Only CLI
version, help and feature output were checked. No real Codex Desktop launch,
post-final subagent lifetime, idle-chat wake, or client-close behavior was tested.

### Large materials

Plan one package for all selected participants. Keep the requested question
and all required evidence. For example, keep every entry on a required reading
list and select only the relevant records from a large supporting catalogue.
Give the user enough source identifiers to check the selection.

Council plans delivery for the complete request in each round. The request
includes the question, instructions, materials, and complete anonymous answers
in Stage 2. It separates user budgets from measured transport capability:

| Limit | Meaning | Default |
| --- | --- | --- |
| `max_context_bytes` | Maximum UTF-8 bytes in the complete logical request, including file delivery | 1,000,000 |
| `max_prompt_bytes` | User cap on the inline prompt; `null` adds no user cap | `null` |
| `max_input_tokens` | Input token budget; `null` adds no user cap | `null` |
| `max_output_bytes` | Captured output budget for each request | 4,194,304 |
| `max_file_bytes` | Snapshot budget for one file; root configuration only | 2,000,000 |
| `max_snapshot_bytes` | Total snapshot budget; root configuration only | 50,000,000 |

Set these in root `limits`. A participant can override the first four per key
through its own `limits`. The existing byte budgets keep their range of 1,024
to 100,000,000. The two optional caps accept positive integers or `null`.
A token count is not a byte count. If `max_input_tokens` is set and the route
has no verified model-specific token counter, Council reports that it cannot
enforce the budget and does not send that request. An unknown model context
window is reported as unknown, not replaced with an estimate.

Preflight reports each route's model settings, delivery methods, and known
transport and model capabilities. The Antigravity baseline is 180,000 inline
UTF-8 bytes, based on local truncation tests. A larger requested inline size
must pass the corresponding local transport check before use. Raising a user
cap alone does not establish transport support.

If the inline request is too large and the route supports file reads, Council
writes the complete request to a private file and sends short read instructions.
OpenCode, Antigravity, and Codex can use this delivery method. Gemini and direct
API routes cannot. The logical byte and token budgets still apply. The runtime
requires confirmed reads that cover every line of the complete request before
it accepts the answer. It does not shorten answers, use excerpts automatically,
or ask another model to compress them.

File delivery keeps UTF-8 text unchanged when each LF line is at most 2,048
bytes. For longer lines, Council writes a JSON array of strings with at most
256 characters per string, one string per line. The reader decodes the strings
and joins them in order without separators. This restores the exact request,
including every anonymous answer. The instructions require consecutive reads
of at most four lines. Codex uses the continuation line and byte offset returned
by `read_material` when another read is needed.

The canonical hash identifies the original request. `packet_encoding`,
`packet_sha256`, `packet_bytes`, and `packet_lines` identify the file that the
reader receives. Its source manifest uses the packet hash and size. The saved
`full-request.txt` always contains the original request; encoded delivery also
saves `full-request.json`. The Codex reader has a known 100,000,000-byte file
bound. A larger derived packet is rejected before dispatch. Other file reader
bounds remain unknown. Snapshot `max_file_bytes` does not limit this derived
packet. These checks establish local delivery and confirmed line coverage;
they do not establish that a model understood the request.

With the default `overflow_policy: "continue_partial"`, a route that cannot
prepare or accept the input is recorded with its reason and zero attempts.
Eligible routes continue. With `"require_all"`, any such failure stops that round
before provider requests. Both policies preserve complete answers from earlier
rounds. A usable Stage 1 answer remains in the ballot if only its peer review
cannot run. Aggregate ranks still need at least two valid ballots.

Each request record includes delivery method, byte counts, effective limits,
capabilities and read evidence. File delivery also saves its complete request
and delivery manifest in the private run directory. These records explain why
a route could run or why it was excluded.

### Selected local files

Use `--source-file PATH` once per local UTF-8 file in architecture mode without
a repository. Use the original file paths. Council copies the selected files
once and keeps their IDs and SHA-256 values in the run. Models use the private
snapshot in both rounds. OpenCode and Antigravity use their read tools. Codex
CLI uses Council's read function through app-server.

In this mode, Council checks local preparation before `context_ready_at` and
the first provider request. `overflow_policy` controls whether an unavailable
route is excluded or stops the round. If a round fails its size or preparation
check, Council records the reason and keeps the prior results. Peer reviews
can read the selected files and receive the complete anonymous answers as
text. They use fresh sessions with no repository or author map.

Reports distinguish successful reads with confirmed ranges from reads for
which the CLI does not confirm the range. Council removes the temporary
copies when the worker finishes. Run artifacts can contain excerpts in
answers. The selected files still go to the selected providers when read.

## Evidence, isolation and statuses

Stage 1 uses the exact same question/context bytes for all participants, with
SHA-256 hashes in the transcript. Preflights run concurrently; after preflight,
all requests are submitted concurrently. CLI seats each receive their own frozen
copy of the same tracked working-tree sources. A diff prompt lists paths changed
since the selected base. The full snapshot inventory stays in the run directory.
Stage 2 starts fresh sessions and uses the saved context. Working directories
are empty unless the run supplies selected local files. All successful answers,
including a reviewer's own, appear in the shuffled anonymous ballot.

Question, context and anonymous answers use lossless JSON data encoding. The
at-sign is escaped as `\u0040` for every route because Gemini otherwise expands
file references from stdin even with tools disabled. Decoding the JSON recovers
the exact original text. This prevents implicit file reads or a different initial
packet in Google; it also protects the peer-review stage from inline file markers.

The snapshot excludes symlinks, credential-like filenames, auto-loaded agent
instructions/configuration, binaries, non-UTF-8 and oversized files. Every omission
is recorded; explicit material files are supplied intentionally and must be reviewed
by the caller. Snapshot limits fail rather than silently trim the input. Git external
diff, textconv and fsmonitor commands are disabled while preparing context. Changes
during preparation cause an error rather than an inconsistent initial package.

Tool restrictions are enforced by the audited CLI permission engines, with
plugins/delegation/extra tools disabled. They are not just prompt instructions or
file mode bits, and are not claimed to be an OS sandbox against a malicious CLI
binary. The selected executables and their installed packages must be trusted.
A failed contract check or conflicting machine policy makes that route
unavailable. An unknown version number alone does not cause failure for
OpenCode or Codex. The original repository is never a participant working directory.

| Collection status | Meaning | Exit code |
| --- | --- | ---: |
| `complete` | Every configured seat supplied an answer and a valid review | 0 |
| `partial` | At least two answers; one or more failed/unavailable seats or invalid reviews | 2 |
| `insufficient_quorum` | One usable answer; no peer ranking | 2 |
| `failed` | No usable answers | 3 |
| Input/configuration error | No supported run could start | 1 |

`complete` collection still has `pipeline_status: awaiting_chairman` until Codex
finishes stage 3. Successful `finalize` returns `0` for both complete and
partial collections. Run outputs include:

- `run.json`: every route, stdout/stderr, timeout/error, exact input hashes,
  successful answers, validated reviews, private label mapping and aggregate ranks.
- `report.md`: separate answers/reviews, ranking, disagreement spread and failures.
- `status` lists input issues by participant and round. `input_too_large`
  means that Council skipped the request. `input_incomplete` means that
  Antigravity returned the incomplete input signal. Council keeps that text
  in the run but excludes it from the answer and ballot counts.
- `initial-context.txt` and stage prompt files: the exact prepared inputs.
- `chairman.md`: handoff instructions requiring verification of every important
  finding, including single-seat claims.
- After Codex finalizes: `final.md` and `verification.json`, with confirmed,
  dismissed and unverified findings and supporting evidence. A finding from the
  current Codex chat can use `chairman` in its `sources` array. `coverage.json`
  links each finding to saved sources and the final report. `fidelity.json`
  records the independent review of the exact input files. Their schemas and
  verification limits are in the [synthesis contract](synthesis-contract.md).

Council asks for `ranked_critiques` and `disagreements` in each new ballot. The critiques
must list every anonymous response once, in order of preference, best first.
Council uses that order for the ranking. A complete ballot with separate
`critiques` and `ranking` fields is also valid. A ballot that mixes the two
formats fails validation.

Council can use one copy of a repeated top-level `ranked_critiques` or
`ranking` field if every copy is valid and the copies are identical. The
transcript retains the original response and records the format and any
identical copies. Conflicting copies and other duplicate keys fail validation.
Council ignores extra top-level fields. It calculates aggregate ranks when it
has at least two valid ballots.

OpenCode keeps the final assistant message separate from intermediate commentary.
The parser can extract one complete JSON object from surrounding text. It rejects
multiple JSON containers, an incomplete object, and a ballot nested in an array.
The original text remains in the transcript. `review_processing` records the
extracted character range and each normalization operation.

Adjacent repeated labels can have one unambiguous order. For example,
`B, A, C, C` becomes `B, A, C` if these are all supplied labels. Council keeps
all distinct assessment text for C in its original order. It does not rewrite
or reconcile conflicting remarks. A nonadjacent repeat such as `B, A, B, C`
still fails validation. A legacy ballot can merge assessments for the same label
because its separate `ranking` field defines the order. Missing or unknown labels
still fail. Identical repeated JSON fields must match before normalization.

### One optional author repair

The root configuration can contain:

```json
"review_repair": {"max_requests": 1}
```

The default is `0`. Set `1` to permit one extra format request for each reviewer
whose successful response remains invalid after local parsing. This request uses
the same configured model, route, and selected credential in a fresh session.
It receives only the expected labels, its own review, and the validation issues.
File reads, web search, and all other tools are disabled. It can correct its own
order but must not invent a preference that its review does not establish.

The coordinator saves the invalid review and repair reservation before dispatch.
`review_attempts` retains both records. `effective_review_attempt` identifies the
accepted record. A participant still supplies at most one vote. A failed repair
leaves the original invalid review available. Protocol errors, tool violations,
provider failures, timeouts, and output limits do not trigger repair. If the full
repair prompt exceeds an input limit, Council skips it without truncation.

A repair uses the current round's base budget or its fixed manual limit. It
does not receive automatic extensions. It can add one full budget to
collection. It can also use more provider quota. Council must confirm the same
selected credential before dispatch. If it cannot, it skips repair with an explicit
reason. The current Antigravity Keychain route does not expose this identity and
therefore skips author repair. This does not affect its normal two-round calls.

Repair artifacts are under `review-repairs/PARTICIPANT/attempt-1/`. A worker loss
after reservation leaves the request outcome unknown. Reading or recovering that
run never dispatches another repair. Old saved runs retain their original counts
and results; reading them does not apply the new ballot parser.
It keeps individual results when a limit or failure prevents aggregate ranking.
The runner removes explicit self-identification and assigns shuffled labels.
It keeps technology names that form part of an argument. Models can still use
text style or details to infer authorship.

Per-seat timeouts trigger subprocess cleanup and retain bounded output.
The runner reports separately if the operating system prevents it from
confirming cleanup.
No failed request is replaced by a simulation, another model or a paid API.
CLIs may retry the same model internally according to their implementation;
the runner adds no transport retry. An enabled author repair is a separate, recorded request.
Google overage billing is disabled explicitly.

Run transcripts contain the submitted question, code and provider output. Store
them outside public repositories. The source ZIP contains no actual run transcript,
authentication file, private source snapshot, provider binary or provider response.

## Independent web research

Set `"web_search": true` on each selected OpenCode, Antigravity, or Codex CLI
participant. The field is optional and defaults to `false`. Unsupported routes
reject this option. A research request through the skill uses a private run
configuration with this option enabled. Use `architecture` mode for research.
Selected local files and inline materials can be used in the same run.

Both rounds can search and read public sources. Local reads still follow the
snapshot scope. Shell commands, file changes, plugins, and other tools remain
blocked. The report retains observed web tool events by participant and round.
A configured capability does not prove that a search returned usable results.
The final answer must cite sources and disclose failed or missing research.

Antigravity uses `search_web` with Google grounding. A separate page-read
tool is unavailable in the verified Gemini transport. Refresh its profile after
installation. OpenCode uses its native `websearch` and `webfetch` tools with
the built-in keyless Exa integration. Search queries go to Exa's public MCP
endpoint. No Exa key is imported. Codex uses its native live web search service.
Do not put credentials, private source text, or private personal data in queries.
Web results can change between rounds. Keep URLs, dates, and material evidence
in the saved answers so the chairman can check the conclusions.

## Codex progress and failure details

Codex records confirmed web operations, selected-file reads, and context
compaction in a private event journal for each participant and round. These
records remain available after a process failure, timeout, or cancellation.
`status` and `results` show saved progress before the final answer is available.
The final report includes the confirmed operations and the failure details.

The journal is stored under `events/stage-N/PARTICIPANT.jsonl` in the run
folder. It uses the configured output size limit. Council validates event
sequence and participant scope. An incomplete final line can be an active
write. A damaged complete record is reported as a journal error.
After a participant stops, an incomplete final line is also reported. Complete
records before that line remain available. The journal does not retry a request.

`error_code` and `error_details` distinguish an unsupported event, a malformed
protocol message, and a policy violation. Diagnostic fields contain only the
processing phase, event method, item type, and failed check. They exclude raw
requests, tool arguments, source text, and login data. Older saved runs can
lack these optional fields and journals.

Context compaction can occur during a long turn. Council accepts the current
compaction item and the older compaction notification from the pinned CLI.
It checks the required compaction ID and type and ignores additional metadata.
Repeated and mixed legacy notifications are passive observations. A missing end
notification is recorded as `incomplete`; it does not reject a valid final answer.
Session checks and tool checks remain strict. Council keeps the same turn and the
evidence collected before compaction. It does not count compaction or partial
progress as a completed answer or ballot.

Journal readers resolve the trusted run root before they open the protected
`events` directory. This supports macOS `/var` and `/tmp` aliases. Symbolic links
below the run root remain blocked. New runs list only Codex routes in
`event_journal_participants`; other routes do not receive Codex evidence rows.

The 2026-12-05 native acceptance used two fresh configured Codex requests through
Codex CLI 0.173.0. A private test process used a 16,384-token compaction threshold
and synthetic input; the installed configuration was not changed. Each round
completed three real compactions, two selected-file reads, and one public web
operation. The second round returned a valid ballot for two synthetic answer
fixtures. Both rounds retained their evidence and final answers. This check did
not call the Google route or establish a Council quorum. The exact payload from
the earlier reported failure remains unavailable. Local fixtures also cover
extra compaction fields, repeated notifications, and process termination.


## Request time limits

Council assigns a budget to each model request. Independent answers, peer
reviews, and format repair are separate requests. The built-in base is 600
seconds. Local preparation is outside the budget. This is not a deadline for
the whole Council run.

Set a shared base with top-level `timeout_seconds`. A participant's
`timeout_seconds` takes priority over this value. A launch option
`--timeout-seconds N` takes priority over both and selects fixed manual limits
for every model. A budget must be a finite number from 0.05 through 3600
seconds. Strings and booleans are not accepted. Omit the top-level and
participant `timeout_seconds` fields to use the built-in base.

### Automatic policy

Automatic time limits are enabled by default, including configurations that
have no `auto_timeout` field. The defaults are:

```json
{
  "timeout_seconds": 600,
  "auto_timeout": {
    "enabled": true,
    "max_extensions": 2,
    "learn_from_history": true
  }
}
```

This fragment shows the default values. None of these fields is required;
the usual participant configuration is still required. `max_extensions` must
be a nonnegative integer. Booleans are not
accepted. Zero disables extensions but still permits a learned base. Use
`enabled: false` for fixed configured budgets. Use `learn_from_history: false`
to keep extensions but disable learned bases. The step is half of the selected
round base. It is not configurable. The system limit is 3600 seconds.

Use `--auto-timeout` or `--no-auto-timeout` on `preflight`, `start`, or `run` to
select the automatic policy for one run. Use `--max-extensions N` to override
the count. That option does not enable a disabled policy. Pass the same options
to preparation and launch. `--timeout-seconds N` always selects fixed limits and
disables automatic increases. Combining it with `--auto-timeout` or
`--max-extensions` is an error. These options do not change the user's
configuration. The detached launch keeps the original configuration hash and
stores overrides in the hashed launch request.

The previous `auto_timeout.grace_seconds` and `auto_timeout.max_seconds` fields
are no longer accepted. Remove both fields and set `max_extensions` to the
required count before launching a new run. Council rejects these fields rather
than silently discarding a previously selected limit. There is no configurable
automatic ceiling. The derived maximum depends on the round base and count.

Preflight accepts `--mode review` or `--mode architecture` to select the matching
history groups. Its default is `architecture`. For a review run, pass
`--mode review` to preflight as well as to launch.

Different resolved participant bases disable the automatic policy for the run.
The configured budgets remain in force. Saved status explains why the policy
is disabled.

Each round uses its own policy. Council first selects a shared base from the
configuration and any usable history estimates. It then tries to collect all
participants. The answer threshold is `max(2, ceil(2 * N / 3))`, where `N` is
the number of participants in that round. For three participants, the threshold
is two. Only distinct participants with final status `ok` count. Errors and
invalid ballots do not count. A successful format repair can make its original
participant count once.

For each round, calculate these values before requests start:

```text
B = shared base for this round
K = max_extensions
step = B / 2
maximum = min(3600, B + K * step)
initial budget = B
```

Saving a valid answer does not immediately change the budget. When an initial
request reaches its current limit, Council checks the answer threshold and the
remaining extension count under the state lock. If both conditions permit an
extension, it adds one step to the shared budget, bounded by the derived
maximum. Each granted increase uses one extension. A final step can be smaller
at the system limit. A request at the system limit cannot use another extension.

For example, three requests start together with a 600-second base and two
permitted extensions. Two valid answers arrive at 180 and 540 seconds. The
budget remains 600 seconds until the third request reaches that limit. Council
then raises it to 900 seconds. If that request is still running at 900 seconds,
Council checks the threshold again and raises the budget to 1200 seconds. At
1200 seconds, no extension remains and the request times out. If fewer than two
valid answers are saved at a boundary, no extension is granted there.

Each model measures the common budget from its own actual request start. A
later start can therefore produce a later stop time. Each extension changes
running initial requests and the budget for initial requests that have not
started. Concurrent boundary checks grant one shared increase. A delayed check
cannot grant several missed extensions. If one more step would already have
expired for the requesting model, that request times out without using an
extension. Tool events, log messages, and status checks do not grant extensions.
Council does not start the next round at the threshold. It waits for all
requests to finish or reach their budgets, then follows the normal
partial-result rules.

The next round calculates a new base; it does not inherit the previous round's
extension count. Format repair receives that round's base or its fixed manual
limit. It does not receive automatic extensions. The automatic policy never
restarts an expired request, retries a provider call, changes a participant,
or sends a duplicate request.

### Duration history

The local history groups observations by route, model, reasoning effort,
Council mode, web-search setting, round, and request kind. Main requests and
format repairs have separate groups. Repair observations do not train the
main-request base. Only request execution time is measured; local preparation
and time spent waiting for an execution guard are excluded.

For each group, use at most the latest 200 observations from the last 90 days.
At least 30 eligible observations are required before the estimate can affect
a base. The estimate is the 95th percentile (`p95`). The round's shared base is
the maximum of the configured base and the available model estimates, bounded
by the 3600-second system limit. The selected base is fixed before dispatch.
The extension step and derived maximum use this selected base. History can
raise a configured base but cannot lower it.

A completed provider response is a measured duration. This includes a review
with an invalid ballot format; response quality is separate from elapsed time.
A timeout is a right-censored observation: the request took longer than the
observed limit, but its completion time is unknown. The Kaplan-Meier estimate
accounts for this distinction. Route errors, cancellations, and interrupted
requests do not train the estimate. If the data cannot establish `p95`, Council
keeps the configured base and records the reason. The estimate is not a promise
that 95% of future requests will finish in time.

The history database is `$XDG_STATE_HOME/council/latency.sqlite3`, or
`~/.local/state/council/latency.sqlite3` when `XDG_STATE_HOME` is not set. It stores
route fingerprints, request identifiers, outcomes, and timings. It does not
store questions, answers, or credentials. Transactions prevent lost concurrent
updates, and request identifiers prevent duplicate observations. Reads from
preflight do not create a missing database. If history is unavailable or
invalid, collection continues without learning and records a warning.

The bounded group wait adapts the [Aggregator pattern in Spring
Integration](https://docs.spring.io/spring-integration/reference/aggregator.html).
The duration estimate follows the [NIST Kaplan-Meier
procedure](https://www.itl.nist.gov/div898/handbook/apr/section2/apr215.htm).
Council keeps separate request budgets rather than one group deadline.

### Manual changes during a run

Increase an active foreground or detached collection with either command:

```bash
python3 scripts/council.py extend --run-dir /private/run/path --timeout-seconds 900
python3 scripts/council.py extend --run-dir /private/run/path --add-seconds 300
```

The first form sets the full budget from each request's start. If a request has
run for four minutes, a 900-second budget leaves eleven minutes. It cannot be
less than any current granted limit, including an automatic increase. The
second form adds time to the granted budgets. It preserves differences between
participants. The two options cannot be combined. Each result must be at most
3600 seconds.

A successful command selects fixed manual limits for the rest of the run,
even if the requested limit equals the current limit. Further automatic
increases stop. Manual limits apply to active requests and later rounds,
including format repair. A rejected command changes neither the limits nor
the automatic policy. A manual limit can exceed the derived automatic maximum,
up to the 3600-second system limit.

Finished and expired requests keep their results. An increase does not restart
a request or send another HTTP request. The request loop checks the current
budget even when a child has closed its output pipes. The outer process owns
the API wall time limit; the HTTP worker has no separate fixed socket timeout.

### State and failure handling

Timeout control uses an owner lock and `timeouts.json`, separate from the
frozen configuration. Expiry, automatic changes, manual changes, and answer
registration share the state lock and atomic writes. Once expiry is recorded,
a change cannot revive the request. Cancellation takes priority. A finished
or stopped collection cannot be extended. Runs made by older runtimes without
timeout control also cannot be extended. New runs use timeout-state schema
version 2. Existing version 1 runs remain readable, and manual increases retain
their version 1 format. The repeated-extension policy applies only to new runs.
Unknown owner state is an error.

`preflight`, `status`, and the report show the configured base, learned estimate,
selected base, extension step, derived maximum, effective limits, used and
permitted extension counts, policy state, and reasons for changes or disabled
behavior. Each granted extension has its own saved history event. The command
receipt confirms a manual change with the run ID, revision, and effective
participant limits. Time measurements use a monotonic clock; wall timestamps
are diagnostic only. If confirmation fails, inspect `status` before another
additive operation.

Codex requests retain the selected login and its original expiry. A manual
increase that would exceed an active request's checked login lifetime,
including the 60-second reserve, is rejected for all participants. If a common
automatic increase cannot fit the checked login lifetime, Council retains the
current budget and records the reason. No credentials are refreshed or replaced.
Automatic extension checks cover running and prepared initial requests that
have not started. Finished requests do not restrict a later extension. If the
checked credentials cannot cover a learned base, Council uses the configured
base and recalculates the step and derived maximum. Future requests check the
current budget during preparation and again before dispatch. Other provider
failures remain possible after an increase.
