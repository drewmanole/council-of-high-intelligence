# Antigravity CLI contract

**The `antigravity` route is unavailable for model requests.** It fails closed.
It does not claim usable Google subscription inference. It does not fall back
to Gemini CLI, an API key, ADC, another model, or another payment method.

The official Linux x64 and macOS Apple Silicon binaries were inspected on
2026-12-03. The updater manifests and the binaries identified version **1.5.23**.

## Explicit route

```json
{
  "id": "seat-google-antigravity",
  "type": "antigravity",
  "command": ["agy"],
  "version": "1.5.23",
  "model": "gemini-4-hydrogen-medium",
  "auth": {"mode": "google_subscription"}
}
```

See [the example](../configs/council.antigravity.example.json). The auth mode
states the requested route. It does not assert that an account was verified.
The model must be an explicit slug. Automatic selectors and Orchestrator are
rejected. `command` names one native executable. Additional arguments and
inline credentials are rejected. No login or upgrade happens during a run.

The example has two seats. Since its Antigravity seat is unavailable, it cannot
produce two valid ballots. Use at least two independently working routes for
a ranking. An unavailable Antigravity seat does not stop healthy participants.

## Verified public behavior

The [official headless reference](https://antigravity.google/docs/cli/headless/)
documents `--print`, JSON output, `--model`, `--agent`, and `--print-timeout`.
An unknown model in headless mode produces an error instead of silently using
another model. `SUCCESS` means a turn completed. It does not prove its policy.
Error states include `ERROR`, `CANCELED`, `INTERRUPTED`, `INVALID`, `WAITING`,
and `RUNNING`. A tool denial can still accompany exit code zero.

The actual 1.5.23 `--help` also exposes `--settings`. It accepts settings as
inline JSON or a file for the current session. Help states they are not saved.
It exposes `--disable-slash-commands` as well. Neither flag is a proof that
all tool and customization paths are disabled.

The [official permissions reference](https://antigravity.google/docs/permissions/?tab=cli)
defines `command`, `write_file`, `read_file`, `read_url`, `execute_url`, and
`mcp` rules. Deny rules have the highest priority. The default execution mode
can be `auto`. A future execution contract must explicitly restrict reads to
the snapshot and deny commands, writes, networking, and delegation. Anonymous
evaluation must expose no tools. Plan mode is not an enforcement boundary.

## Why execution remains blocked

The [authentication reference](https://antigravity.google/docs/install?tab=cli)
describes shared account credentials and OS keyring lookup. API-key requests
use `modelProvider=gemini`. ADC uses `AGY_ADC_AUTH`. The inspected command
interface has no verified assertion that the selected cached identity is a
personal subscription. Council does not read or copy private token stores to
guess that identity.

The [settings reference](https://antigravity.google/docs/settings?tab=cli)
describes separate global and workspace hooks, MCP, and plugin configurations.
It also describes `useG1Credits`, which permits credits after plan quota is
exhausted. A session settings override alone does not establish isolation of
all those sources. Council does not edit shared settings or enable credits.

The [custom agent reference](https://antigravity.google/docs/subagents/)
documents an explicit `tools` list. Zero-tool behavior, implicit tools, and
the full customization boundary were not verified on 1.5.23. An
[upstream report for 1.5.10](https://github.com/google-antigravity/antigravity-cli/issues/1615)
describes ignored restriction keys and a global `init.tools` catalog. That
report motivates checking the actual model declarations. It does not prove
that the current version has the same defects.

The macOS binary lists a quota command, `agy usage`. Its help describes output
formats. It does not describe a check that binds a later headless invocation
to a specific account and billing mode. The `agy agents` command produced
empty output in both a temporary empty workspace and a temporary Git repository
with an agent configured with `tools: []`. These probes used a fresh home
directory and no account credentials. They did not establish that a headless
session selects that agent or limits its tools.

These gaps block both first opinions and anonymous evaluation. The adapter
does not construct a model command. To enable the route, verify personal
authentication, billing, startup customizations, tool declarations, and
permission enforcement for an authenticated headless session.

## Distribution evidence

The [official installer](https://antigravity.google/cli/install.sh) identifies
the platform manifests. The archives were downloaded separately and checked
against the SHA512 values in those manifests. Only the regular
`antigravity` files were extracted. The installer was not run.

Both archives are from the
[official 1.5.23 release](https://github.com/google-antigravity/antigravity-cli/releases/tag/1.5.23).

* Linux x64 [manifest](https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json) and [archive](https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.23-4790387785728000/linux-x64/cli_linux_x64.tar.gz).
  Archive SHA512 `cc4e39f1b45ea810ffebb0616d0d411202462429078fc95bd70ca944f6d9845c55b07c2a768107b19460aa8b7cdd83ec6894d050d43eba56dcee36414ca88397`.
  Executable SHA256 `df8abb2cbdec63537fef6ff2dc4b9cc5791b5de73630dfcc0e6c83339d18d6c9`.
* macOS arm64 [manifest](https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/darwin_arm64.json) and [archive](https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.23-4790387785728000/darwin-arm/cli_mac_arm64.tar.gz).
  Archive SHA512 `cb909cb8f3d72d2681b7f024fb7d95b58ef7fdffbca8f762bb839685b3f17ad537c15b4633aa3fb33fbd41f3414f59e14d7d637582a9186e817d901cf0e1ff90`.
  Executable SHA256 `11b89f933b5657a42eb487f3ba20ede6520441989d89776a4a30a41ceb4b7744`.

The adapter copies the selected executable to a private temporary directory
and checks the copy against the SHA256 for the current platform. It starts
only that copy. An update to the original executable cannot change the copy
used by the probe. It checks `--version` and the required `--help` flags in
an empty workspace with a fresh environment and a size limit on the output.
The environment excludes the original home, auth variables, proxies, and
the session bus. The probe cannot authorize a model request.

## Test scope

Offline tests verify configuration rejection, version and flag failures,
safe JSON diagnostics, and the fail-closed boundary. They assert that probes
never receive a prompt or a credential. Original settings and token markers
stay unchanged. Shell and file-write markers do not run. There is no billing
fallback. Two healthy fixture providers can still complete anonymous voting
and produce a ranking when the Antigravity seat fails.

Real binary checks cover version, help, and the refusal to execute. The Linux
check used the official x64 1.5.23 binary. The macOS check used the official
arm64 1.5.23 binary. No personal Google login, live model response, quota
failure, or actual tool enforcement was tested. Running the probes does not
trace the binary's system calls. See [local Codex setup](local-codex.md) for
Codex Desktop behavior.

To repeat the probe, select the verified executable for the current platform.

```bash
COUNCIL_NATIVE_AGY_COMMAND='["/absolute/path/to/agy"]' \
  python3 -m unittest discover -s tests -p test_antigravity.py -v
```

The adapter does not preserve raw auth diagnostics. Its JSON inspector returns
only status and boolean fields. It never accepts `SUCCESS` as model, auth, or
permission evidence. Credentials do not enter reports.
