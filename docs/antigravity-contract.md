# Antigravity CLI contract

Council checks the selected native Antigravity CLI before both stages. It does
not require an exact CLI version. Use a separate CLI profile and sign in with a
personal Google account. The route
uses the selected model and sets `useG1Credits` to `false` for the session.

## Set up the route

Run `agy-login` with the selected executable and an absolute profile path.
See the [local Codex guide](local-codex.md#antigravity-cli) for the command.
Set `auth.mode` to `google_subscription` and `auth.profile_home` to the same
profile path. Set `model` to one slug available in the account. See the
[panel example](../configs/council.antigravity.example.json).

Council starts the CLI with the account sign-in route. It supplies no API key
or Application Default Credentials. Sign in and select the user account in
`agy`. Council does not read or copy tokens. A missing login, invalid model or
unavailable quota leaves the seat unavailable without changing its route.
The local check does not confirm access to a model.
The interactive sign-in command checks the resulting profile and uses
`agy usage` to confirm account access without sending a prompt. The local
guide documents the managed profile refresh command. Refresh retains the
account state and updates only Council's managed files.

## Run a round

The adapter starts a new process for each round. It writes one JSON message
on standard input and reads the result from the event stream. In a normal run,
the first round can read regular files inside the copied repository snapshot.
The second round has an empty workspace and receives the prepared prompt and
the anonymous answers. Council retains the selected model, its answer and safe
status details. It does not save the raw Antigravity stream or error output.
See [headless mode](https://antigravity.google/docs/cli/headless/).

The managed profile contains Council's agents and hooks. Council excludes
project rules, hooks, MCP configuration and plugins from the snapshot. It
checks the managed profile files before it sends data. In a normal run, the
`PreToolUse` hook permits snapshot reads in the first round. With web search off, the second
round denies all tool calls, including `manage_task`. Antigravity 1.5.23 can
still declare that built-in tool to the model even with an empty tool list.
The hook blocks execution. Council checks that the policy receipt and CLI
events belong to the same conversation before it saves a result.
See [hooks](https://antigravity.google/docs/hooks/)
and the [upstream tool report](https://github.com/google-antigravity/antigravity-cli/issues/1015).

## Web research

Set `web_search` to `true` on this participant to allow native `search_web`
in both rounds. The default is `false`. Council binds this permission to the
invocation nonce, round and conversation receipt. File reads still use the
snapshot rules. Commands, writes, plugins and subagents remain blocked.

The verified CLI uses a separate grounded generation request to complete
`search_web`. Its Google transport returns search results and source links.
A separate URL-read operation was not available in the local Google fixture.
Do not claim that a participant opened a page from the search permission alone.
The report records the search tool status. The answer must identify source
links and distinguish unavailable evidence from confirmed information.

The native loopback test completes a search in each round. The server returns
synthetic grounding data and receives no real account credentials. This checks
the CLI path and hook permission. It does not check live Google search results.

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

These hashes record the historical test builds. They are not an allowlist.
On macOS, Council requires a valid Google signature with TeamIdentifier
`EQHXZ8M8AV`. On Linux, use an explicitly selected executable from a trusted
source. A behavior check does not establish the publisher of a Linux binary.
Council copies the native executable to private state, checks that it did not
change during the copy, and records its SHA-256. A compatibility guard checks
the same private copy before dispatch.

## Local compatibility checks

Council uses a temporary managed profile, test credentials, and a loopback
provider to check both rounds. It checks stream parsing, the selected CLI model,
policy receipts, permitted source reads, and denied commands, writes, and
unapproved tools. The provider request must use the selected model or its
verified Gemini effort normalization. The embedded CLI catalog and native tests
established the `-low`, `-medium`, `-high`, and `-xhigh` suffix convention across
Gemini 3.8 and Gemini 4 families. This rule has no list of permitted model names.
Compound suffixes such as `-extra-low` and `-low-thinking`, other effort names,
and non-Gemini model aliases have no assumed normalization. An unknown mapping
fails the local check. Council also binds the selected slug through the init
event and requires one transport model during each fixture turn.
Web-enabled checks exercise the native search path with synthetic grounding.
The operating system blocks external network access; the local proxy also
rejects CONNECT requests. No account credentials or user materials enter the
check. An unavailable isolation mechanism leaves the route unavailable.

The shared cache identifies the binary, adapter code, platform, selected model,
and required tool mode. A new build repeats the behavior check. An unsupported
flag, response event, or tool policy fails with a compatibility error. A changed
version number alone does not fail.

The fixture uses a test API transport to exercise the CLI and managed hooks.
It does not verify Google subscription authentication, account entitlements,
quota, or production billing. Real runs retain `google_subscription`, reject
API-key and ADC routing, and keep `useG1Credits` disabled. The preflight reports
provider authorization as not checked.

## Validation limits

In selected-file mode, Council permits reads of the listed snapshot files in
both rounds. The invocation policy ties that list to the current session.
The current hook requires managed profile version 4. Use `agy-profile refresh` to
update the hook and keep the existing Google sign-in and Keychain access.

The baseline inline transport capability is 180,000 UTF-8 bytes in both rounds.
This leaves space for the text that the verified 1.5.23 build adds to the
request. Local tests found that the CLI can cut the end of a larger request
before it sends it and still report success. A configured `max_prompt_bytes`
above the baseline requires a local complete-payload check at that size. The
check verifies the beginning, middle and end markers in both rounds. Its cache
key includes the requested size, CLI and adapter. A failed check rejects that
route instead of assuming that a larger number makes the transport reliable.

If the complete request exceeds the verified inline capability, Council can
place it in a private selected file and send short read instructions. The
logical `max_context_bytes` budget still applies. A result is accepted only
when confirmed reads cover the complete request. No answer is shortened.
Requests with LF lines above 2,048 bytes use a lossless JSON string array.
Each string has at most 256 characters. The read instructions require
consecutive ranges of at most four lines, then JSON decoding and exact
concatenation. This keeps a long answer paragraph below the bounded response
size of a file read. Normal short lines remain unchanged. The delivery record
keeps separate hashes for the canonical request and the actual packet. The
private run directory retains the original request and any encoded packet.
Local packet tests establish exact reconstruction and line coverage. They do
not establish live provider acceptance, model comprehension, or an unknown
Antigravity file-size limit.
`overflow_policy` determines whether a route failure excludes that route or
stops the round before provider requests. See [large materials](local-codex.md#large-materials).

An Apple Silicon test used the real 1.5.23 executable with a local provider
fixture. The second-round agent still declared `manage_task`. The managed
hook denied a request to run it. First-round tests allowed a file inside the
snapshot and denied a read outside it. These tests used synthetic inputs.
Set `COUNCIL_NATIVE_AGY_COMMAND` to a JSON array that contains the path to the
verified executable to run `test_antigravity_native.py`.

An authenticated check still requires a personal Google account and an
accessible model. Complete the local sign-in in the Council profile, then
check the two rounds with a synthetic diff before sending project data.
