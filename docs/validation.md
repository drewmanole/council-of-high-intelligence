# Implementation and validation report

This report records checks of the original local fork before the macOS beta.
Its test results apply to that revision. See [the local guide](local-codex.md)
for current use and validation limits.
See [background collection validation](durable-council-validation.md) for the
new lifecycle tests and Antigravity verification limits.

## Source provenance

- Council of High Intelligence base: `0xNyk/council-of-high-intelligence`, commit `fe66500239c88034d9badf53b5c4cff95e3d4329` (upstream version 1.2.0).
- Three-stage reference: `karpathy/llm-council`, commit `92e1fccb1bdcf1bab7221aa9ed90f9dc72529131`.
- Both exact snapshots were available. The base `SKILL.codex.md` and reference `README.md` / `backend/council.py` were read at those commits.
- Local runtime version: `1.0.0`. Work was performed in a separate local checkout. No remote repository was changed and no fork was published.
- Upstream `LICENSE` is byte-for-byte unchanged. Attribution is retained in the original files and expanded in `NOTICE.md`.

## Delivered behavior

The local Codex skill calls a standard-library Python runner. Stage 1 sends one common question/material package concurrently to explicitly selected OpenCode/Venice, Gemini CLI and optional OpenAI-compatible API seats. CLI participants can inspect related source files in separate frozen copies, through read/search tools only. An API participant receives only supplied materials and has no tool interface.

Stage 2 creates fresh processes/requests in empty working directories. It repeats the same question/materials and adds shuffled, anonymized successful answers. No repository snapshot or tools are available. A strict JSON review must critique and rank every supplied response exactly once. Invalid or missing ballots never enter the denominator; failures are not simulated or replaced. Per-seat route, captured output, errors, timeout, input hash and available model/tool telemetry are retained.

The chairman is the current Codex chat. The skill requires it to read every important finding, including low-ranked and single-seat findings, verify against code/callers/tests, retain unresolved disagreements and record confirmed/dismissed/unverified evidence. `finalize` records that work; it does not mechanically prove the natural-language verification. Collection and chairman completion have separate statuses.

## Audited routes

| Route | Audited contract | Explicit example |
| --- | --- | --- |
| OpenCode CLI | 2.4.4, `5b84793faccfc258d866080ae3d9bdc3586c6ae9` | `opencode run --standalone --format json --model venice/kimi-k3-1-pro --agent council --title 'Council review' --archived` |
| Google Gemini CLI | 0.72.0, `6b254d01e029c1e5bef86cd321f8abdd762e577f` | `gemini --model gemini-3.8-flash --prompt '' --output-format json --approval-mode default --extensions none --policy <private-policy-file>` |
| Direct API | OpenAI-compatible chat completions, no tools/redirects/retries | `POST {base_url}/chat/completions` with exact configured model and selected environment credential |

The CLI prompts are supplied through stdin. Executable argv, model, version and one auth source are explicit. OpenCode supports a named environment key, a selected native Venice key in a read-only SQLite database, or selected legacy `auth.json`. Gemini supports a selected existing OAuth token file or a named API key; it never switches between them. Its model availability chains and helper aliases all point to the selected model, and credit overages are disabled.

`agy` is explicitly unsupported in this minimal implementation: a sufficient isolated per-run configuration/auth/billing contract was not established. There is no silent switch from it to Gemini. Other CLI versions and Gemini models require a contract audit, not merely an edited model string. Native provider internals are not independently attested: OpenCode NDJSON lacks served-model identity, and Gemini statistics report requested model IDs.

## Concrete issues addressed

1. The upstream Codex instructions could create `[Simulated]` seats and switch provider/auth routes on failure. The executable Codex path removes those behaviors and records `partial`, `insufficient_quorum` or `failed` collection explicitly.
2. OpenCode V2 changed permission names/schema and can attach to a shared server. The adapter uses the audited V2 contract, `--standalone`, an isolated profile, denied plugins/MCP/skills/delegation and no auxiliary title/summary/compaction models.
3. Gemini's plain `--model` can still lead to availability/helper routing. Singleton chains, fixed aliases and explicit billing/auth settings remove configured alternatives. Google's retired `gemini-2.5-pro` name is rejected because it automatically routes to another model as of December 1, 2026.
4. Actual Gemini headless preprocessing expands `@file` references before tool permissions. Lossless JSON Unicode escaping is applied uniformly to question, material and peer-answer data for every route. Native tests prove these markers remain data in both stages.
5. Context collection could load project instructions, expose symlinks/secrets, run Git external filters, or race with changing code. A bounded tracked-file snapshot excludes those sources, records omissions, disables Git external helpers and checks for concurrent changes.
6. The upstream installer did not include an executable Codex runtime. It now copies the full runtime, examples, documentation, license and attribution to the current `~/.agents/skills/council` location. Legacy hosts remain separate and their regression checks are retained.
7. Subprocesses receive closed stdin, concurrent output draining, bounded output and a wall timeout that kills the full process group. Fresh stage-2 profiles prevent session/history carryover.
8. Complete-ranking validation replaces permissive prose extraction; ties and ranking spread remain visible. Anonymization removes known author/model-family identifiers, with its semantic limits stated explicitly.

## Verification environment and exact commands

All commands ran from the local project root unless stated otherwise. Host: Linux; Python: 3.12.16. Provider credentials were synthetic fixtures. Native provider CLIs were installed separately for contract probes, outside the deliverable.

### Complete suite, including real CLI contract probes

The exact environment values used in this workspace were:

```bash
export COUNCIL_OPENCODE_TEST_BIN='/workspace/scratch/d47a57df6168/opencode-contract-bin/node_modules/@opencode/cli-linux-x64/bin/opencode'
export COUNCIL_NATIVE_GEMINI_COMMAND='["/opt/codex/runtimes/codex-primary-runtime/dependencies/node/bin/node", "/workspace/scratch/d47a57df6168/google-contract/runtime/node_modules/@google/gemini-cli/bundle/gemini.js"]'
python3 -m unittest discover -s tests -v
```

Result:

```text
----------------------------------------------------------------------
Ran 100 tests in 35.577s

OK
```

Exit code: **0**. **100 tests passed; no skips**. Nine tests exercise the actual audited CLIs against localhost fake APIs (six Google, three OpenCode). All other tests use local fixture processes, temporary Git repositories and local HTTP/parser fixtures. Reproduce the native tests by replacing the two environment values with your own installed audited executables; without those variables the nine native checks are explicitly skipped.

| Area | Evidence |
| --- | --- |
| Explicit routing | Actual native CLI HTTP requests use the configured model; unknown OpenCode model fails; Google terminal quota makes exactly one generation request; API redirects/model mismatch/tool calls fail |
| Identical inputs and parallelism | Exact stage-1 stdin/request-body equality, equal prompt hashes and overlapping execution intervals for three routes |
| Read isolation | Actual read/glob/grep calls succeed inside the snapshot; external reads/searches, shell/write and hostile project config/plugins do not execute |
| Fresh stage 2 | Distinct PIDs, homes and directories; no source files; native requests expose no tools; forced forbidden calls denied |
| Implicit parsing | Native Gemini does not expand encoded file markers or execute literal shell-interpolation syntax in either stage |
| Anonymization/ranking | Private label map, randomized ordering, identity/family redaction, strict coverage, duplicate/unknown/omitted label rejection, exact tie preservation |
| Partial runs | One participant error/timeout/mutation or invalid review is excluded, successful seats continue, no simulated answer or retry/provider/auth replacement |
| Credentials | Only explicitly selected fixture credentials enter isolated state/environment; known keys are redacted from saved errors/output |
| Installation | Actual temporary install, complete runtime/license/config copy, use from unrelated cwd, and zero provider calls during config validation |
| Chairman | Pending-to-complete finalization, per-finding sources/disposition/evidence, single-seat minority retained |

### Repository and installation checks

```bash
python3 scripts/validate-roster.py
```

Result: `members: 18  checks: 166` and `[PASS] SKILL.md and agent frontmatter agree`; exit 0.

```bash
./scripts/council-simulation-checklist.sh
```

Result: all checklist checks passed, ending `Checklist complete.`; exit 0. The optional shellcheck subcheck reported `shellcheck not installed; skipped`. This was not claimed as a shellcheck pass.

```bash
bash -n install.sh scripts/council-simulation-checklist.sh
./install.sh --dry-run
./install.sh --dry-run --codex
python3 scripts/council.py validate-config --config configs/council.local.example.json
python3 scripts/council.py validate-config --config configs/council.api.example.json
git diff --check
```

Results: syntax and dry-run commands exit 0; example validation returns `status: valid`, 2 and 3 participants respectively, and `provider_calls: 0`; whitespace check exits 0.

The separate patch is generated against the exact base. Packaging verifies `git apply --check` and then actually applies the patch in a freshly extracted base snapshot. Every patched path, byte and symlink is compared with the staged source tree. The ZIP is extracted and compared with the same tree; `LICENSE` is compared against the original base. Neither archive contains `.git`, node_modules, provider executables, credentials, private code or run transcripts.

## Verification boundaries

**No live Google, Venice or other authenticated provider request was tested. No macOS-host execution was performed.** These are working CLI/API adapters verified with local stubs and actual CLI/fake-server contract tests, not evidence of your account's entitlements, quota or model availability. No keys or live-provider responses belong to this source package.

Tool restrictions rely on trusted, audited CLI implementations and their permission engines, not an OS-level sandbox against a malicious executable. Known central/managed configuration conflicts and unsupported versions fail closed. API seats cannot inspect more code than the supplied initial materials. Explicit identifier removal does not prevent authorship inference from style. The Codex chairman must perform the final substantive code verification and accurately report any remaining uncertainty.

## Modified existing files

- `.github/workflows/lint.yml`
- `.gitignore`
- `CLAUDE.md`
- `README.md`
- `SKILL.codex.md`
- `install.sh`
- `scripts/council-simulation-checklist.sh`

## Added files

- `NOTICE.md`
- `configs/council.api.example.json`
- `configs/council.local.example.json`
- `docs/gemini-contract.md`
- `docs/local-codex.md`
- `docs/opencode-contract.md`
- `docs/validation.md`
- `scripts/council.py`
- `scripts/council_runtime/__init__.py`
- `scripts/council_runtime/api.py`
- `scripts/council_runtime/api_worker.py`
- `scripts/council_runtime/common.py`
- `scripts/council_runtime/config.py`
- `scripts/council_runtime/context.py`
- `scripts/council_runtime/gemini.py`
- `scripts/council_runtime/opencode.py`
- `scripts/council_runtime/protocol.py`
- `scripts/council_runtime/runner.py`
- `tests/fixtures/fake_cli.py`
- `tests/test_api.py`
- `tests/test_common.py`
- `tests/test_config.py`
- `tests/test_context.py`
- `tests/test_gemini.py`
- `tests/test_install.py`
- `tests/test_opencode.py`
- `tests/test_opencode_native.py`
- `tests/test_protocol.py`
- `tests/test_runner.py`

## License checksum

`LICENSE` SHA-256: `678df73993b4b6709cd80aed556263ef5cdcffd5e7d6a7d796c828bf36baa4c7` (identical to upstream).
