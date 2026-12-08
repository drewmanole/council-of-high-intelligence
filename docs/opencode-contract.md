# OpenCode adapter contract

Audited on 2026-12-03 against **OpenCode 2.4.4**, tag `v2.4.4`, commit
`5b84793faccfc258d866080ae3d9bdc3586c6ae9`. This is source provenance, not a
runtime version requirement. The installed CLI must pass local interface and
policy checks before a provider request. OpenCode V2 renamed `permission` to `permissions`, `bash` to `shell`,
and `task` to `subagent`; V1 configuration is not this adapter's contract.

## Explicit route

The executable is user configured. For each stage the adapter starts a fresh
process with this argument vector and writes the whole prompt to stdin:

```bash
opencode run --standalone --format json \
  --model venice/kimi-k3-1-pro --agent council \
  --title 'Council review' --archived
```

There is no `--continue`, `--session`, shared server attachment, `--auto`, or
shell string. `--standalone` ensures that the process's isolated configuration
and credentials belong to this run. CLI errors, malformed output, an absent
terminal `stop`, and policy violations fail that participant.

Select the route with the participant's complete `provider` object:

```json
{
  "id": "venice",
  "package": "@opencode/ai/providers/venice",
  "base_url": "https://api.venice.ai/api/v1"
}
```

`id` selects the provider prefix in `model`. `package` selects a built-in
`@opencode/ai/providers/` module. `base_url` is an explicit HTTPS endpoint without
credentials, query or fragment. External packages and provider plugins are not
loaded. Local contract checks use the selected provider and model before a live
request. The selected provider must expose the model through its bundled catalog.
Existing configurations without `provider` keep the Venice route above. The example
`venice/kimi-k3-1-pro` exists in the audited binary's bundled catalog with tool
support. Model-catalog fetching is disabled. The adapter does not invent model
aliases or map unknown IDs. An unavailable explicit ID fails in OpenCode's
`SessionRunnerModel.select`; it does not enter default-model selection.

## Authentication choices

Choose exactly one authentication source in the council configuration. The
adapter never tries another source after failure.

Environment variable:

```json
{"mode": "env", "env": "VENICE_API_KEY"}
```

An existing OpenCode V2 login, with one explicitly chosen credential:

```json
{
  "mode": "opencode_db",
  "path": "~/.local/share/opencode/opencode.db",
  "credential_id": "cred_REPLACE_WITH_YOUR_VENICE_CREDENTIAL_ID"
}
```

Find the database location and the Venice connection ID in your own terminal:

```bash
opencode debug paths db
opencode auth list --format json
```

Copy the `connections[].id` for the intended provider credential. Paths can
vary with XDG settings or release channels. The adapter opens the selected
SQLite database read-only and selects only that credential's `integration_id`
and `value`. It requires the selected provider ID, type `key`, and no custom metadata.
It does not start the user's OpenCode server, modify the database, or copy
other credentials, sessions, plugins, or remote Console configuration.

A separately retained OpenCode V1 API-key login is also supported explicitly:

```json
{"mode": "opencode_auth_json", "path": "~/.local/share/opencode/auth.json"}
```

Only the selected provider entry with `type: "api"` and its key is read. OAuth/external methods,
credential metadata, missing keys, and unknown database schemas fail closed.
The selected key is passed as `COUNCIL_PROVIDER_API_KEY` only to the isolated subprocess.
Generated configuration contains an environment reference, never the key.
Known keys echoed in captured output are redacted by the runner.

## Tool and configuration isolation

Every invocation receives a private configuration directory, isolated user
state, and a clean environment. The adapter sets:

- `OPENCODE_CONFIG_DIR` to its generated private directory.
- `OPENCODE_CONFIG_PROJECT_DISABLE=1` and the compatible
  `OPENCODE_DISABLE_PROJECT_CONFIG=1`.
- `OPENCODE_DISABLE_CLAUDE_CODE=1`.
- `OPENCODE_DISABLE_MODELS_FETCH=1`.
- `OPENCODE_DISABLE_FILEWATCHER=1`.

No original `OPENCODE_*`, proxy, provider, plugin, or startup environment is
inherited. `--pure`/`OPENCODE_PURE` are not used: they are not the audited V2
CLI contract. Machine/system configuration and macOS managed preferences
outrank user configuration, so their presence produces an explicit error.

Stage 1 uses both ordered `permissions` and hard `policies`: deny everything,
then allow only `read`, `grep`, and `glob`; explicitly deny
`external_directory`. `tool.use` policies remain effective after saved
approvals or agent permissions. MCP, external plugins, skills and new integration connections are denied.
Web tools are denied unless the participant has `web_search: true`. Only the selected model provider is allowed. The Exa search integration is
also allowed when web search is enabled. LSP, formatters, snapshots, sharing and automations are disabled.

OpenCode checks an external path before reading or searching it. The
`external_directory` denial blocks `..` traversal and absolute paths outside
the snapshot. Because OpenCode regards its entire discovered Git worktree as
internal, the adapter rejects a snapshot with `.git` in it or any ancestor.
The runner supplies a fresh copy without symlinks, Git metadata or executable
project configuration. The source repository is not the CLI working directory.

With web search disabled, a normal Stage 2 uses an empty working directory
and denies all tools.
In selected-file mode, both rounds restrict local `read` to the listed
snapshot paths. Council checks the observed read paths and records confirmed line
ranges. It discards the raw OpenCode stream in this mode. The second round
uses a fresh session and receives the prompt and anonymous answers on stdin.

Hidden `title`, `summary`, and `compaction` agents are disabled; the title is
provided explicitly. Automatic and background compaction and warming are off.
This removes auxiliary model requests. A vendor failure cannot select another
provider, model, credential, or billing route. Native transient retries, if
performed by OpenCode, remain on the selected route and are bounded by the
runner's overall timeout; they are visible as NDJSON retry events.

## Optional web research

Set `web_search` to `true` on this participant to allow the native `websearch`
and `webfetch` tools in both rounds. Local file permissions do not expand.
Write, shell, new integration connections, MCP tools and project plugins stay
denied. Web responses are untrusted source material. The system instruction
requires public search terms and source links, and prohibits private source
text or credentials in queries and URLs.

The generated configuration explicitly selects the built-in `exa` search
provider. Search queries go to `https://mcp.exa.ai/mcp`. The pinned provider
implementation supports requests without an API key. Council imports no Exa
credentials and selects no other provider after an error. Service availability
and rate limits can cause a search to fail. The selected model key goes
only to its configured provider endpoint. Native `webfetch` reads HTTP or HTTPS
pages and checks redirect destinations against its URL permissions.

Council records the web tool, query or URL, completion status and selected
search provider in the route transcript. Web calls do not count as confirmed
local source reads. A search error does not establish that the model researched
the web. Inspect the tool events and source links in the answer.

The contract was checked against the pinned source files
[`websearch.ts`](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/tool/plugin/websearch.ts),
[`webfetch.ts`](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/tool/plugin/webfetch.ts)
and the [Exa provider](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/plugin/websearch/exa.ts).

## Checks and their limits

The adapter has local unit tests for explicit routing, the selected credential,
no auth fallback, compatibility checks, settings isolation and output validation.
An optional integration test runs the **real Linux OpenCode 2.4.4 binary**
against a **fake localhost Venice-compatible streaming endpoint**, with a
fixture key. No live Venice authorization or paid model was used.

The native probe checks the actual tools exposed to the fake model; successful
read/grep/glob; rejected external reads/searches; forced shell/write attempts;
ignored hostile project configuration/plugin; unchanged snapshot contents;
zero tools in stage 2 with web search disabled; exact `kimi-k3-1-pro` on every HTTP request; and failure
of an unknown selected model without provider fallback.

Commands used during implementation:

```bash
python3 -m unittest discover -s tests -p 'test_opencode.py' -v
```

Result: 9 tests passed.

```bash
COUNCIL_OPENCODE_TEST_BIN=/workspace/scratch/d47a57df6168/opencode-contract-bin/node_modules/@opencode/cli-linux-x64/bin/opencode \
python3 -m unittest discover -s tests -p 'test_opencode*.py' -v
```

Result: 12 tests passed in 4.219 seconds. The optional native binary was
installed outside the project and is not included in the source archive.
For current native checks, set `COUNCIL_OPENCODE_TEST_BIN` to the selected native
executable. The reusable probe checks its actual interface and policy instead
of requiring `2.4.4`. Without that variable, native tests are skipped.

macOS execution and live provider authentication were not exercised here.
The macOS managed-preferences rejection is covered by a unit test; native
policy execution was observed on Linux. OpenCode's NDJSON stream does not
include the served model in `step_start`; the report distinguishes the explicit
configured route from provider-side attestation. The fake API tests assert the
actual outbound request model. This is a CLI tool-policy boundary, not an OS
sandbox for an untrusted or replaced OpenCode executable.

## Audited official sources

- [CLI run, stdin and NDJSON renderer](https://github.com/anomalyco/opencode/tree/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/cli/src/run)
- [CLI argument schema](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/cli/src/commands/commands.ts)
- [Server environment handling](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/cli/src/server-process.ts)
- [Explicit model selection and no default fallback](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/session/runner/model.ts)
- [File access and external-directory checks](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/file-access.ts)
- [Read, grep and glob tool implementations](https://github.com/anomalyco/opencode/tree/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/tool/plugin)
- [Credential SQLite schema](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/credential/sql.ts)
- [Credential value schema](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/schema/src/credential.ts)
- [Native Venice endpoint](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/ai/src/providers/venice.ts)
- [Bundled model catalog](https://github.com/anomalyco/opencode/blob/5b84793faccfc258d866080ae3d9bdc3586c6ae9/packages/core/src/models-dev/snapshot.txt)
- [Current permissions documentation](https://opencode.ai/docs/permissions/)
- [Current policy documentation](https://opencode.ai/docs/policies/)

The web-mode native check uses OpenCode 2.4.4 with a local model server and
a local HTTP page. In both rounds it confirms that `websearch` and `webfetch`
are exposed, page fetch succeeds, selected files can be read, and outside file
reads, write and shell calls fail. Search event parsing has fixture checks.
The public Exa search endpoint was not called in these checks.

## Final answer selection

The adapter groups visible text by assistant message ID. It uses only the message
that ends with `step_finish.reason = "stop"` as the final answer. Intermediate
visible messages remain in `commentary`. Reasoning text is not added to the answer.
All observed tool events still pass policy checks, including events before the
final message. Message IDs and session IDs must remain consistent. Identifierless
local fixtures use step boundaries and cannot mix with identified messages.
