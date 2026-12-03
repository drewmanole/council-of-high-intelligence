# Background collection and Antigravity validation

Checked base: `dd34b33587e538d00c9519316b6456bdedde1442`.
Target: `drewmanole/council-of-high-intelligence`, branch `main`.
Validation date: 2026-12-03. Host: Linux. Python: 3.12.16.

## Implemented behavior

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

## Automated checks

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

## Verification limits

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
