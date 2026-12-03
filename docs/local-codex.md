# Local Codex guide

## Scope and requirements

Use one `council` skill in the local Codex desktop app on macOS to review a diff
or ask an architecture question. This distribution adds a small Python runner
inside the upstream project; it does not require a web app, server, package
manager for Python, or a separate paid chairman model.

Requirements: Python 3.11+, Git, and the explicitly selected provider CLIs.
The audited contracts are OpenCode **2.4.4** and Google Gemini CLI **0.72.0**.
Version mismatches are errors, not a reason to relax tool restrictions or
automatically upgrade the user's tools. Use separate installations if necessary.
The maintained Google model in this distribution is **`gemini-3.8-flash`**; see
[the Google contract](gemini-contract.md) for its strict routing configuration.

Local checks use fixtures on macOS. Production authentication, provider access,
and skill discovery in Codex Desktop still need a live check. See
[validation](validation.md) for the earlier contract probes.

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

Copy one of the examples from `configs/` to `~/.config/council/config.json`.
Edit the copy before a run. For each participant, select the model and one
authentication source. For a CLI participant, set the executable and exact version.
Prefer absolute executable paths if the desktop app has a different PATH from
your shell. `command -v opencode` and `command -v gemini` show shell locations.
If a participant uses another name to identify itself, add that name to its
`identity_aliases` array. For example, use `"identity_aliases": ["Model X"]`.

### OpenCode and Venice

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
selected native Venice API-key row, with SQLite in read-only mode. Custom gateways,
OAuth adapters and provider plugins are not imported. The generated configuration
uses the native Venice provider and `https://api.venice.ai/api/v1` explicitly.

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

The current `agy` CLI was researched, but this minimal distribution does not
claim an audited per-run isolation/routing contract for it. Choosing `type: agy`
is an explicit unsupported-route error; no automatic switch to `gemini` occurs.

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

> $council Review this branch against its merge-base with main.

> $council Should the payment retry worker share the ledger transaction?
> Use the attached requirements and this repository as context.

Codex writes the common question/materials once, runs the script, reads the
results, verifies findings and synthesizes in the same chat. The Python runner
does not create a second Codex session. The default configuration path is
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

An explicit manual run after your own authorization setup:

```bash
python3 "$HOME/.agents/skills/council/scripts/council.py" run \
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

## Evidence, isolation and statuses

Stage 1 uses the exact same question/context bytes for all participants, with
SHA-256 hashes in the transcript. Preflights run concurrently; after preflight,
all requests are submitted concurrently. CLI seats each receive their own frozen
copy of the same tracked working-tree sources. A diff prompt lists paths changed
since the selected base. The full snapshot inventory stays in the run directory.
Stage 2 starts fresh sessions in empty working directories and uses the saved
context. All successful answers, including a reviewer's own, appear in the
shuffled anonymous ballot.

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
Unknown versions or conflicting machine policies fail closed. The original
repository is never used as a participant working directory.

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
- `initial-context.txt` and stage prompt files: the exact prepared inputs.
- `chairman.md`: handoff instructions requiring verification of every important
  finding, including single-seat claims.
- After Codex finalizes: `final.md` and `verification.json`, with confirmed,
  dismissed and unverified findings and supporting code locations. A finding
  from the current Codex chat can use `chairman` in its `sources` array.

The runner checks each ballot for unknown or duplicate labels and missing
positions. It calculates aggregate ranks when it has at least two valid ballots.
It keeps individual results when a limit or failure prevents aggregate ranking.
The runner removes explicit self-identification and assigns shuffled labels.
It keeps technology names that form part of an argument. Models can still use
text style or details to infer authorship.

Per-seat timeouts trigger subprocess cleanup and retain bounded output.
The runner reports separately if the operating system prevents it from
confirming cleanup.
No failed request is replaced by a simulation, another model or a paid API.
CLIs may retry the same model internally according to their pinned implementation;
the runner adds no retry. Google overage billing is disabled explicitly.

Run transcripts contain the submitted question, code and provider output. Store
them outside public repositories. The source ZIP contains no actual run transcript,
authentication file, private source snapshot, provider binary or provider response.
