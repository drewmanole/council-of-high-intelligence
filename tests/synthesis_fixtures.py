"""Build independent-review fixtures for offline finalization tests."""

import json
from pathlib import Path

from council_runtime.synthesis import file_hash, saved_sources


def gate_inputs(output, synthesis, verification):
    output, synthesis, verification = map(Path, (output, synthesis, verification))
    result = json.loads((output / "run.json").read_text())
    bundle = saved_sources(output, result)
    report = synthesis.read_text()
    items = []
    for index, entry in enumerate(json.loads(verification.read_text())):
        refs = [{"source_id": row["id"], "quote": row["text"]}
                for row in bundle["sources"] if row["id"].startswith("stage")
                and row["id"].split("/", 1)[1] in entry["sources"]]
        items.append({"id": f"F{index + 1}", "finding": entry["finding"], "source_refs": refs,
                      "report_quote": report, "disposition": "included", "reason": entry["evidence"],
                      "verification_index": index})
    coverage = synthesis.with_suffix(".coverage.json")
    coverage.write_text(json.dumps({"schema_version": 1, "collection_sha256": bundle["collection_sha256"],
                                   "reviewed_sources": [row["id"] for row in bundle["sources"]], "items": items}))
    fidelity = synthesis.with_suffix(".fidelity.json")
    audit = {"schema_version": 1, "reviewer_id": "offline-independent-review-fixture", "status": "passed",
             "collection_sha256": bundle["collection_sha256"], "synthesis_sha256": file_hash(synthesis),
             "verification_sha256": file_hash(verification), "coverage_sha256": file_hash(coverage),
             "reviewed_sources": [row["id"] for row in bundle["sources"]], "issues": []}
    fidelity.write_text(json.dumps(audit))
    return coverage, fidelity
