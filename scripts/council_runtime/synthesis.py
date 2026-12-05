"""Check source coverage and bind an independent review to exact input files."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .common import RouteError


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_bundle(result: dict, context: str) -> dict:
    """Keep all saved answers, including text from invalid peer ballots."""
    sources = [{"id": "question", "text": result.get("question", "")},
               {"id": "materials", "text": context}]
    for stage in (1, 2):
        for row in result.get(f"stage{stage}", []):
            if isinstance(row.get("text"), str) and row["text"].strip():
                sources.append({"id": f"stage{stage}/{row['participant_id']}",
                                "status": row.get("status"), "text": row["text"]})
    basis = {key: result.get(key) for key in
             ("question", "context_sha256", "stage1", "stage2", "counts", "disagreements", "collection_status")}
    basis["context"] = context
    encoded = json.dumps(basis, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return {"schema_version": 1, "collection_sha256": hashlib.sha256(encoded).hexdigest(), "sources": sources}


def saved_sources(output: Path, result: dict) -> dict:
    context = output / "initial-context.txt"
    return source_bundle(result, context.read_text(encoding="utf-8") if context.exists() else "")


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate field in synthesis input.")
        value[key] = item
    return value


def _load(payload: bytes) -> dict:
    value = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique,
                       parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Non-finite value.")))
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise RouteError("Synthesis input must be a version 1 JSON object.")
    return value


def _fields(value: dict, expected: set[str], label: str) -> None:
    if not isinstance(value, dict) or set(value) != expected:
        raise RouteError(f"Invalid {label} fields.")


def _text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RouteError(f"Provide nonempty {label}.")
    value.encode("utf-8")
    return value


def _reviewed(value, expected: set[str]) -> None:
    if (not isinstance(value, list) or any(not isinstance(item, str) for item in value)
            or len(value) != len(expected) or set(value) != expected):
        raise RouteError("Review every saved source exactly once.")


def validate_synthesis(output: Path, result: dict, synthesis: Path, verification: Path,
                       coverage: Path, fidelity: Path, entries: list, *,
                       synthesis_bytes: bytes, verification_bytes: bytes) -> tuple[dict, dict, bytes, bytes]:
    """Check structure and exact references. The independent agent checks meaning."""
    bundle = saved_sources(output, result)
    sources = {row["id"]: row["text"] for row in bundle["sources"]}
    report = synthesis_bytes.decode("utf-8")
    coverage_bytes, fidelity_bytes = coverage.read_bytes(), fidelity.read_bytes()
    cover, audit = _load(coverage_bytes), _load(fidelity_bytes)
    _fields(cover, {"schema_version", "collection_sha256", "reviewed_sources", "items"}, "coverage")
    if cover["collection_sha256"] != bundle["collection_sha256"]:
        raise RouteError("Source coverage belongs to a different collection.")
    _reviewed(cover["reviewed_sources"], set(sources))
    if not isinstance(cover["items"], list):
        raise RouteError("Coverage items must be an array.")
    seen = set()
    used_verification = set()
    for item in cover["items"]:
        _fields(item, {"id", "finding", "source_refs", "report_quote", "disposition", "reason", "verification_index"},
                "coverage item")
        identity = _text(item["id"], "coverage item ID")
        if identity in seen:
            raise RouteError("Coverage item IDs must be unique.")
        seen.add(identity)
        _text(item["finding"], "finding")
        _text(item["reason"], "coverage reason")
        if item["disposition"] not in ("included", "merged", "excluded"):
            raise RouteError("Invalid coverage disposition.")
        index = item["verification_index"]
        if type(index) is not int or not 0 <= index < len(entries):
            raise RouteError("Coverage must reference a saved verification entry.")
        used_verification.add(index)
        if _text(item["report_quote"], "report quote") not in report:
            raise RouteError("A coverage item is absent from the synthesis.")
        refs = item["source_refs"]
        if not isinstance(refs, list) or (not refs and entries[index]["sources"] != ["chairman"]):
            raise RouteError("Provide source references for participant findings.")
        for ref in refs:
            _fields(ref, {"source_id", "quote"}, "source reference")
            source_id = _text(ref["source_id"], "source ID")
            if source_id not in sources or _text(ref["quote"], "source quote") not in sources[source_id]:
                raise RouteError("A source reference does not match the saved text.")
            if source_id.startswith("stage") and source_id.split("/", 1)[1] not in entries[index]["sources"]:
                raise RouteError("A source reference does not match the verification sources.")
    if used_verification != set(range(len(entries))):
        raise RouteError("Include every verification entry in source coverage.")

    _fields(audit, {"schema_version", "reviewer_id", "status", "collection_sha256", "synthesis_sha256",
                    "verification_sha256", "coverage_sha256", "reviewed_sources", "issues"}, "fidelity review")
    _text(audit["reviewer_id"], "independent reviewer chat ID")
    _reviewed(audit["reviewed_sources"], set(sources))
    hashes = {"collection_sha256": bundle["collection_sha256"], "synthesis_sha256": hashlib.sha256(synthesis_bytes).hexdigest(),
              "verification_sha256": hashlib.sha256(verification_bytes).hexdigest(),
              "coverage_sha256": hashlib.sha256(coverage_bytes).hexdigest()}
    if any(audit[key] != value for key, value in hashes.items()):
        raise RouteError("The fidelity review is stale. Review the exact current files.")
    if audit["status"] != "passed" or not isinstance(audit["issues"], list):
        raise RouteError("An independent fidelity review must pass before finalization.")
    for issue in audit["issues"]:
        _fields(issue, {"finding", "evidence", "severity", "resolved"}, "fidelity issue")
        _text(issue["finding"], "fidelity finding")
        _text(issue["evidence"], "fidelity evidence")
        if issue["severity"] not in ("material", "minor") or type(issue["resolved"]) is not bool:
            raise RouteError("Invalid fidelity issue.")
        if issue["severity"] == "material" and not issue["resolved"]:
            raise RouteError("Resolve every material fidelity issue before finalization.")
    return cover, audit, coverage_bytes, fidelity_bytes
