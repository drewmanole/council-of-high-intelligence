# Google CLI contract

Audited on 2026-12-03 against official `@google/gemini-cli` **0.72.0**, tag
`v0.72.0`, commit `6b254d01e029c1e5bef86cd321f8abdd762e577f`.
Node.js 20 or newer is required by that package. The runner checks `--version`
and rejects every other version before giving the CLI credentials or a prompt.
No CLI is installed or upgraded by a council run.

## Explicit supported route

```json
{
  "id": "google",
  "type": "gemini",
  "command": ["gemini"],
  "version": "0.72.0",
  "model": "gemini-3.8-flash",
  "auth": {
    "mode": "oauth",
    "credentials_file": "~/.gemini/oauth_creds.json"
  }
}
```

`command` can contain an absolute executable path. Prefix arguments cannot
include CLI flags: the adapter owns the model, session and permission options.
The executable is trusted local software, not a security sandbox for arbitrary
programs supplied in configuration.

An existing OAuth token file is copied into a new private `GEMINI_CLI_HOME` for
each invocation. The original credential file and user settings are not changed.
No extension, MCP server, hook, history, agent, skill or policy from that user
profile is copied. A login stored only in a keychain is not supported by this
adapter. A missing/expired login fails; it does not select an API key. Log in
interactively with the pinned official CLI before running the skill if needed.
For an OAuth account that requires an explicit project, `auth.project_env` can
name the environment variable holding that project ID.

Alternatively, explicitly select the existing API credential:

```json
"auth": { "mode": "api_key", "env": "GEMINI_API_KEY" }
```

Only that named variable is mapped to the child process's `GEMINI_API_KEY`.
OAuth, Vertex, ADC, proxy and endpoint variables are not implicitly inherited.
OAuth and API-key modes are separate configurations, never fallback candidates.
`billing.overageStrategy` is set to `never`; an OAuth quota error cannot enable
AI-credit overages. An explicitly selected API key uses that key's billing as
usual.

## Why the model restriction exists

This minimal adapter intentionally supports only **`gemini-3.8-flash`**.
`--model` alone is insufficient to promise no model substitution in this CLI.
Auto and Gemini 3 model families have availability chains; preview IDs can be
rewritten when access differs; helper roles have independent model aliases.

The adapter enables the documented dynamic model configuration and replaces all
availability chains (`preview`, `auto-preview`, `default`, `auto-default`,
`lite`) with a single `gemini-3.8-flash` entry. That entry is also its own
last-resort model and has `maxAttempts: 1`; all fallback actions require a prompt,
which headless execution cannot grant. Its explicit model-ID resolution is the
same ID with no conditional rewrites. The complete internal alias table points
to the same model, and alias overrides are removed. It never enters plan mode,
which otherwise changes fallback actions to silent. Thus neither quota handling
nor an internal helper has a configured alternative model.

`gemini-3.8-flash` has a stable, non-preview definition in the pinned CLI and is
not subject to the CLI's preview-access downgrade. The adapter deliberately
rejects `gemini-2.5-pro`: Google's December 1, 2026 deprecation route redirects
that API name to another model. See the official
[deprecation schedule](https://ai.google.dev/gemini-api/docs/deprecations) and
[changelog](https://ai.google.dev/gemini-api/docs/changelog).

Output is additionally rejected if `stats.models` contains any other ID or no
model evidence. Those statistics describe the CLI's requested model; they are
not independent attestation of provider internals. This check supplements the
pre-request singleton configuration. The adapter does not claim that the model
is available to every OAuth account. An unavailable model fails the seat.
Supporting another model or CLI version requires a new contract audit; it cannot
be enabled simply by changing the example's model string.

## Invocation and tool enforcement

With the prepared council request on stdin, the actual argv is:

```text
gemini --model gemini-3.8-flash --prompt "" --output-format json --approval-mode default --extensions none --policy /private/run/state/gemini-policy.toml
```

The empty prompt flag selects headless mode. Every stage starts a new process
and a new private CLI profile. There is no `--resume`, continued session or
previous-conversation context.

The upstream headless parser expands raw `@file` references before tool
permissions are checked, including when the normal tool registry is empty.
The shared council protocol therefore sends the question, prepared materials
and anonymous answers as JSON data, escaping every `@` as the valid JSON
Unicode escape `\u0040`. Every participant receives the same encoded prompt;
decoding the JSON preserves the exact original data. This prevents implicit
file inclusion from changing one participant's initial context or causing
stage-two reads. The native tests exercise an existing `@related.txt` in both
stages and verify that its contents are never included. They also verify that
shell interpolation syntax stays literal.

Stage 1 exposes only `read_file`, `list_directory`, `glob` and `grep_search` via
the official `tools.core` allowlist. A user-tier TOML policy denies `*` at
priority 900 and allows those four names at 950. The built-in implementations
validate canonical paths against the disposable snapshot workspace before
reading. Credential state is outside that workspace. The coordinator removes
symlinks from the snapshot. Tool policies do not grant arbitrary shell, edits,
delegation, networking, hooks, skills or MCP capabilities.

Stages 2 and 3 use an empty `tools.core` list and the same deny-all policy with
no exceptions, plus an empty working directory. Automatic context filenames and
directory-tree inclusion are disabled. An adapter-owned empty `.gemini/.env`
file prevents ancestor environment-file discovery. Its hash is included in the
workspace manifest allowance; it contains no context or secrets.

Gemini 0.72.0 requires root ownership for system-settings and admin-policy
files. This adapter uses its isolated **user** settings and `--policy`, which
work for ordinary macOS accounts. If central system settings/defaults or TOML
policies exist, the route fails closed rather than overriding an administrator
or relying on an unknown merged configuration. If the executable or policy
contract is unsupported, no alternate CLI, model, authentication method or
payment mechanism is selected.

The CLI reports a single JSON object with response, per-model statistics,
per-tool statistics, warnings and errors. The adapter validates this envelope.
Any reported forbidden tool, context-only-stage tool attempt, file mutation,
missing model evidence, provider error or incomplete-turn warning excludes that
answer. The coordinator captures stdout/stderr, timeout, exit code and route.

## Why Antigravity is not enabled

Official Antigravity CLI now documents `agy -p`, explicit `--model`, JSON output
and permission rules. However, the audited public contract places permissions
in a shared global settings file and does not establish a sufficient independent
per-run settings/authentication override for this adapter. `--mode plan` alone
is not accepted as enforcement. This implementation therefore explicitly uses
Gemini CLI; it does not silently translate `agy` to `gemini`. A future agy
adapter needs its own isolation, auth/billing and tool-contract verification.

## Evidence and test scope

Primary sources:

* [Official headless reference](https://geminicli.com/docs/cli/headless/)
* [Official configuration reference](https://geminicli.com/docs/reference/configuration/)
* [Official policy engine](https://geminicli.com/docs/core/policy-engine/)
* [Pinned availability selection](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/availability/policyHelpers.ts)
* [Pinned single-model policy](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/availability/policyCatalog.ts)
* [Pinned model aliases](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/config/defaultModelConfigs.ts)
* [Pinned model resolution](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/config/models.ts)
* [Pinned path validation and tool registry](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/config/config.ts)
* [Pinned headless input handling](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/cli/src/nonInteractiveCli.ts)
* [Pinned file-reference preprocessing](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/cli/src/ui/hooks/atCommandProcessor.ts)
* [Pinned policy loading](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/policy/config.ts)
* [Pinned OAuth loading](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/code_assist/oauth2.ts)
* [Official agy headless contract](https://antigravity.google/docs/cli/headless/)
* [Official agy permissions](https://antigravity.google/docs/permissions/)

`tests/test_gemini.py` includes adapter tests without any installed CLI. Its
optional native-contract tests execute the actual 0.72.0 package against a
localhost fake Google API, including tool calls and quota failures. These
verify CLI behavior, **not live Google access**. API keys, OAuth authorization,
subscription entitlements and macOS execution were not tested against live
Google services. Fake credentials are generated locally by the tests.

To run the optional native checks with a separately installed audited CLI:

```bash
COUNCIL_NATIVE_GEMINI_COMMAND='["/absolute/path/to/gemini"]' \
  python3 -m unittest discover -s tests -p test_gemini.py -v
```

The local HTTP endpoint override is set only inside those tests; the production
adapter never inherits it.
