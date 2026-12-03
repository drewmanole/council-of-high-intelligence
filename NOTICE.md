# Attribution and source provenance

This is a local modification of **Council of High Intelligence** by **0xNyk**.
The upstream MIT license and copyright notice are retained unchanged in `LICENSE`.
The new runtime and tests are distributed under the same MIT license.

- Upstream: <https://github.com/0xNyk/council-of-high-intelligence>
- Exact base: `fe66500239c88034d9badf53b5c4cff95e3d4329` (main snapshot supplied for this work).
- Protocol inspected: `SKILL.codex.md` at that exact commit.
- Three-stage reference: **LLM Council** by **Andrej Karpathy**,
  <https://github.com/karpathy/llm-council>.
- Exact reference: `92e1fccb1bdcf1bab7221aa9ed90f9dc72529131` (master snapshot supplied for this work).
- `README.md` and `backend/council.py` were read at the exact reference commit.
  Both requested snapshots were available. The orchestration/ranking implementation
  here is new code inspired by that design, not a bundled copy of its backend.

The Karpathy reference includes all successful first answers in each peer ballot,
including a reviewer's own answer. This runtime retains that convention, adds a
random shuffle, fresh processes, strict complete JSON rankings and failure states.
The current Codex chat performs the chairman stage with an explicit code-verification
record. The upstream persona modes remain available in the original other-host files.

No endorsement by upstream authors, Google, OpenCode, Venice or OpenAI is implied.
This source distribution does not include provider CLIs, credentials, private
repository data or paid provider responses.
