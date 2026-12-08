# Background collection and Antigravity validation

This document records validation for PR 2. The base is
`dd34b33587e538d00c9519316b6456bdedde1442` in
`drewmanole/council-of-high-intelligence`.

## Current macOS arm64 validation for `2026.12.15-beta`

On 2026-12-05, targeted checks covered the Codex collector, private event
journals, OpenCode message selection, ballot normalization, optional author
repair, configuration, saved jobs, and release packaging. Local process tests
covered cancellation and worker loss. Release fixtures covered immutable
reruns and interrupted uploads. Skill metadata and instruction validation used
an isolated Python environment. Markdown checks ran separately.

Two live Codex requests used the verified 0.173.0 executable and the configured
model and login. Each request completed three real compactions, two selected
source reads, and one public web operation. The second request returned a valid
ballot. A private acceptance process used a lower compaction threshold; it did
not change installed settings. The candidate answers and source files were
synthetic fixtures.

One live OpenCode 2.4.4 review used the configured Venice model. It returned a
valid ballot on its first request. No live author repair was required. Local
process and adapter fixtures cover repair success, failure, account changes,
input limits, cancellation, and dispatch errors. A replay of the saved DeepSeek
stream selected its final message and accepted its adjacent repeated label,
while retaining both assessments. The replay did not change the saved run.

These checks did not establish a new three-participant Council quorum. The
Google route and managed profile were not changed. Antigravity author repair
is skipped because the adapter cannot confirm its selected Keychain identity.
The exact event payload from the original compaction failure remains unavailable.

## Historical macOS arm64 validation for `2026.12.4-beta`

On 2026-12-04, 138 selected tests passed. The tests used the verified
`agy 1.5.23` and OpenCode `2.4.4` executables with local test servers. The
Antigravity checks covered both rounds, receipt mismatches, and the profile
lock after forced worker exit.

Council updated a version 1 profile made by commit `81a6b2f`. It preserved
the test account files and settings byte for byte. A second test stopped
the refresh before the new version marker was written. Council refused to
start Antigravity. A second refresh recovered the files and completed the
update.

The macOS workflow checks the pinned Antigravity archive and executable
before it runs the native tests. Live Google subscription access and the
combined Antigravity and OpenCode/Venice run still require account access.

## Historical macOS arm64 validation for `2026.12.2-beta`

Validation date: 2026-12-03. This section describes the probe-only adapter.

The launch receipt confirms only worker startup. The `context_ready_at`
timestamp and `context_sha256` appear after the worker captures the snapshot
and saves the initial context. A context failure records the failed check and
the seats that did not start. `stop` records a request for the selected run.
It preserves saved answers and reviews. A state lock serializes recovery and
finalization. `run.json` records the final result after the worker stops and
the chairman output files are saved.

The staging check used a private temporary installation. Both skill
validators accepted the package with version `2026.12.2-beta`. The behavior
review traced launch, continued work, resume, stop, and finalization through
the skill and CLI. The review did not run a live Codex Desktop session.

The real macOS arm64 `agy 1.5.23` passed the isolated version and help tests.
The executable matched the hash in the Antigravity contract. The adapter
still rejects model requests. Google account identity, use of credits after
plan quota, workspace isolation, and zero-tool peer review remain unverified.
See [the Antigravity contract](antigravity-contract.md).

Skillshare 0.37.0 scanned the staged package with the `strict` profile and
the `HIGH` threshold. The command returned exit code 1. It skipped no files
and reported two `shell-execution-0` findings on `subprocess.Popen` in
`common.py` and `jobs.py`. Both calls use `shell=False` and pass argument
lists. Separate scanner fixtures returned the same finding for direct
execution and for execution through a shell. The
[published rule](https://github.com/runkids/skillshare/blob/cc7896c0b2f04eb1d1a2f9a2ee41f40616039a0e/internal/audit/rules.yaml#L226-L230)
matches the call name. An approved scanner must pass the full package audit
before user installation. The user skill directory was not changed.

## Historical initial PR validation on Linux

Validation date: 2026-12-03. Python: 3.12.16.

### Implemented behavior

The Codex skill delegates each runner operation to one native subagent. The
parent continues work. A new `start` command launches an independent POSIX
worker and returns an acknowledgement. `status` and `results` read saved work
without contacting providers. Existing `run` and `finalize` remain supported.

The worker saves completed answers and ballots as they arrive. It saves the
anonymous label map before peer review. An advisory lock identifies its
owner. A lost worker becomes an interrupted run. Saved evidence remains
available, and no request is retried. Aggregate ranking requires two valid
ballots. The current chat still verifies findings and records the synthesis.

The separate `antigravity` adapter recognizes the official CLI contract but
refuses inference. The required personal-subscription and tool restrictions
remain unverified. See [the Antigravity contract](antigravity-contract.md).

### Automated checks

The final suite included the inspected real `agy` binary for version/help only:

```bash
COUNCIL_NATIVE_AGY_COMMAND='["/absolute/path/to/agy"]' \
  python3 -m unittest discover -s tests -v
```

Result: **136 tests, 127 passed, 9 skipped**. Runtime: 20.005 seconds.
The skipped checks require separately installed real Gemini and OpenCode
binaries. No live provider inference was performed.

| Area | Checked behavior | Evidence type |
| --- | --- | --- |
| Background launch | Start returns while a provider is held; collection finishes after the launcher exits | Real local processes and fixture providers |
| Durable state | Fresh CLI processes read status and results; reused run paths are rejected | Real local processes |
| Startup | Bounded unconfirmed receipt, spawn failure, lock ownership independent of PID reuse | Real local processes and injected spawn failure |
| Compatibility | Relative CLI paths, old synchronous artifacts, existing routes and finalization | Local fixtures and regression tests |
| Parallel collection | Identical inputs, overlapping CLI/API calls, independent responses | Fixture processes and local HTTP server |
| Anonymous review | Fresh empty workspaces, no API tools, hidden identity map, strict ballots | Fixture providers and protocol tests |
| Provider failure | Successful seats continue, failures remain visible, no model/auth/billing replacement | Fixture providers |
| Interruption | SIGKILL preserves completed answers; SIGTERM preserves ballots and cleans subprocess groups | Real local processes and fixture providers |
| Quorum | One ballot yields no ranking; two valid ballots yield a ranking, including partial runs | Protocol and lifecycle tests |
| Credentials | Selected fake secrets are absent from durable artifacts; unselected auth is not inherited | Synthetic credentials and marker files |
| Antigravity guard | Unknown builds never start; inspected build receives only version/help probes and remains unavailable | Stub checks and the real Linux x64 binary |
| Installation | Runtime, examples and docs are copied into an isolated test destination | Temporary installation; no user skill installation |

Additional checks passed:

* `git diff --check`.
* `bash -n install.sh scripts/council-simulation-checklist.sh`.
* `python3 scripts/validate-roster.py`: 18 members, 166 checks.
* `./scripts/council-simulation-checklist.sh`.
* `validate-config` for all three JSON examples, with zero provider calls.
* Markdownlint 0.47.0 for the CI document set and the changed contract guides.

Shellcheck was not installed locally. The checklist reports that check as
skipped. CI retains its Shellcheck step. The macOS CI job now includes the
background lifecycle tests; this local report does not claim a macOS run.

### Verification limits

**Antigravity:** The official Linux x64 1.5.23 archive checksum was verified.
The actual binary passed version/help probes and the refusal test. No personal
Google login, subscription request, tool execution, or quota transition was
tested. An unavailable route is not working subscription support. Tests prove
that Council stops before inference; they do not prove the CLI enforces the
desired restrictions during inference.

**Codex:** Local version/help/feature probes found `codex-cli 0.172.0-alpha.2`.
No real Codex Desktop delegation, post-final lifetime, automatic wake-up, or
client-close behavior was tested. The skill does not depend on those behaviors.
See [the host limits](local-codex.md#host-lifetime-and-notification-limits).

**Hard termination:** Same-host process detachment survives an ordinary
launcher exit. It does not promise survival across host teardown or restart.
A hard kill can leave in-flight provider calls or private temporary state.
Status recovery keeps saved evidence and does not rerun providers.

**Skillshare:** The reported 0.37.0 `HIGH` finding on `subprocess.Popen` at
`common.py:171` in the base remains unresolved. Explicit subprocess calls
remain in `common.py` and the new `jobs.py`. No scanner rule was disabled,
suppressed, or hidden. Skillshare was absent locally, so the scan was not rerun.

No credentials, private transcripts, downloaded binaries, or token stores are
included in the changes. No release or automatic merge is part of this work.


## CLI compatibility checks on 2026-12-08

Candidate `2026.12.17-beta` was checked on macOS arm64 with OpenCode `2.4.5`
and Codex CLI `0.174.0`. A targeted set of 113 tests passed with no skipped tests.
It covered compatibility/cache rules, configuration, preflight, both adapters,
Codex event checks, and the affected foreground/background and package boundaries.
This was not a full repository test run.

The native checks ran the actual executables with local test servers and test
credentials. Both rounds and all file/web mode combinations were checked.
OpenCode also checked a second selected model, rejected an unknown model,
ignored hostile project configuration, and preserved the source snapshot.
Codex checks included a real signed executable copy and rejection of an unsigned
executable. Shell and write attempts were rejected. The remaining advertised
`request_user_input` helper was forced to run; Default mode rejected it without
a user question. Native network isolation separately rejected an external TCP
connection while the local test endpoints remained available.

Preflight with the two existing route configurations returned `ready` for
OpenCode `2.4.5` and Codex `0.174.0`. The previous `2.4.4` and `0.173.0` baselines
produced warnings. `provider_calls` was `0`; provider authorization remained
`not_checked`. A second preflight in the ordinary Codex execution sandbox used
both cached results without a cache write lock or a new compatibility probe.

The Codex native backend was a private test Responses provider, not the built-in
OpenAI service. Web mode checked flags and synthetic hosted-search events; it
did not check ChatGPT account access or real public search. OpenCode web mode
checked tool exposure and local page reads, not a live Exa request.

The Linux bubblewrap path was reviewed but not executed on this host. Bundle
resource and symbolic-link identity were tested with local fixtures. A real
signed CLI application bundle was not run. Skill and metadata validators passed
on a separate staged candidate. The active skill installation was not changed.


## Version-free CLI configuration

Candidate `2026.12.18-beta` was checked on macOS arm64 on 2026-12-08.
All four CLI adapters now use local behavior checks. Legacy CLI `version`
strings are removed from normalized configuration without a warning.
Executable versions and hashes remain diagnostic data.

The following focused checks passed across the final runs and affected reruns:

| Check group | Passed tests |
| --- | ---: |
| Configuration, compatibility, and preflight | 40 |
| OpenCode and Codex adapters, including native checks | 46 |
| Gemini adapter and native checks | 18 |
| Antigravity adapter and version/help check | 24 |
| Managed Antigravity profile | 23 |
| Native Antigravity regressions | 4 |
| Affected collection, worker, and package scenarios | 8 |
| Total | 163 |

Native checks used OpenCode 2.4.5, Codex CLI 0.174.0, Gemini CLI 0.72.0,
and Antigravity CLI 1.5.23 with loopback providers and generated credentials.
The Antigravity probe checked both rounds in all four file/web profiles.
Additional native checks confirmed the supported Gemini effort-suffix mapping;
a regression rejects an unrelated model in the first transport request.
Unknown-tool attack events are checked only inside the fixture probe. The
production stream parser still rejects unknown tools and events.

A candidate preflight returned `ready` for the three existing routes and a
Gemini test route: four ready participants, with `provider_calls: 0`.
The Gemini test route used a temporary CLI package and a generated API key.
The existing installed skill, user configuration, and managed profile did not
change. The temporary package passed the skill and metadata validators.
An independent code and scenario review found no unresolved material defect
after the diagnostics and model-mapping corrections.

These checks do not establish provider account access, subscription transport,
OAuth overage billing, or live web search. Linux namespace dispatch was checked
with unit tests; native bubblewrap execution was not run on this macOS host.
Codex remains limited to macOS arm64 with a valid OpenAI signature.
