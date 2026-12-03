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

Production authentication, provider availability and a macOS host were not tested
in this development environment. Tests use local fixtures; optional contract
probes use the real CLIs against localhost fake APIs. See [validation](validation.md).

## Manual installation

Extract the downloaded source ZIP, open Terminal in its project directory, then:

```bash
./install.sh --codex-only
mkdir -p "$HOME/.config/council"
cp configs/council.local.example.json "$HOME/.config/council/config.json"
```

The installer copies the Codex skill, complete runtime, examples, documentation,
license and attribution to `~/.agents/skills/council`. It does not log in, install
provider CLIs, copy credentials, or edit any reviewed project. Refresh the Codex
skill list and select `council`, or mention `$council` in the local project chat.
Local skill locations are documented by [OpenAI](https://learn.chatgpt.com/docs/build-skills).

For a different supported skill parent, use `--codex-dir /absolute/parent`; the
destination is `/absolute/parent/skills/council`. Avoid duplicate installations
with the same skill name. Existing `~/.codex/skills/council` installations are not
deleted automatically.

Edit `~/.config/council/config.json` before the first run. Each participant must
select its actual executable, exact version, model and one authentication source.
Prefer absolute executable paths if the desktop app has a different PATH from
your shell. `command -v opencode` and `command -v gemini` show shell locations.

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

For a manual smoke check without provider calls:

```bash
python3 "$HOME/.agents/skills/council/scripts/council.py" validate-config \
  --config "$HOME/.config/council/config.json"
```

An explicit manual run after your own authorization setup:

```bash
python3 "$HOME/.agents/skills/council/scripts/council.py" run \
  --config "$HOME/.config/council/config.json" \
  --mode review --repo /absolute/path/to/repository --diff HEAD \
  --question-file /absolute/path/to/question.txt \
  --material /absolute/path/to/requirements.txt \
  --output /absolute/path/to/new-run-directory
```

`--diff HEAD` includes tracked staged/unstaged changes, not untracked files or
an entire branch's changes. For branch review, pass the intended base commit
(usually a separately resolved merge-base). Repeat `--include relative/file`
to explicitly copy untracked files and `--material file` to supply patches or
requirements. Architecture mode accepts an optional repository and no diff.

## Evidence, isolation and statuses

Stage 1 uses the exact same question/context bytes for all participants, with
SHA-256 hashes in the transcript. Preflights run concurrently; after preflight,
all requests are submitted concurrently. CLI seats each receive their own frozen
copy of the same tracked working-tree sources. Stage 2 starts fresh sessions in
empty working directories and reuses the saved context without another repository
scan. All successful answers, including a reviewer's own, appear in the shuffled
anonymous ballot, following Karpathy's source implementation.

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
finishes stage 3. Run outputs include:

- `run.json`: every route, stdout/stderr, timeout/error, exact input hashes,
  successful answers, validated reviews, private label mapping and aggregate ranks.
- `report.md`: separate answers/reviews, ranking, disagreement spread and failures.
- `initial-context.txt` and stage prompt files: the exact prepared inputs.
- `chairman.md`: handoff instructions requiring verification of every important
  finding, including single-seat claims.
- After Codex finalizes: `final.md` and `verification.json`, with confirmed,
  dismissed and unverified findings and supporting code locations.

Unknown/incomplete/duplicate rankings are invalid, never inferred from prose.
Only valid ballots enter the denominator. Exact rank ties remain ties. Identifier
redaction and shuffled labels hide explicit attribution; they cannot prevent a
model inferring authorship from writing style or semantic clues.

Per-seat timeouts terminate the full subprocess group and retain bounded output.
No failed request is replaced by a simulation, another model or a paid API.
CLIs may retry the same model internally according to their pinned implementation;
the runner adds no retry. Google overage billing is disabled explicitly.

Run transcripts contain the submitted question, code and provider output. Store
them outside public repositories. The source ZIP contains no actual run transcript,
authentication file, private source snapshot, provider binary or provider response.
