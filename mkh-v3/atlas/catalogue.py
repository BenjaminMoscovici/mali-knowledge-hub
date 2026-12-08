"""Read-only public Atlas projections. Companion tools keep their own interfaces."""

from functools import lru_cache
import json
from pathlib import Path

from source_coverage import manifest_coverage

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
RESEARCH = ROOT.parent / "research"


@lru_cache(maxsize=1)
def atlas_metadata():
    taxonomy = json.loads((RESEARCH / "atlas-taxonomy.json").read_text())
    audit = json.loads((RESEARCH / "atlas-integration-audit.json").read_text())
    return taxonomy, audit


def catalogue(knowledge):
    taxonomy, audit = atlas_metadata()
    records = []
    for source in knowledge.sources.values():
        key = source["id"]
        metadata = taxonomy["sources"].get(key, {})
        coverage = manifest_coverage(source, detail=True)
        bundle = source.get("edition_snapshot", {})
        original = bundle.get("original", {})
        tables = [
            {"name": t["name"], "title": t["title"], "rows": t["row_count"], "headers": t["headers"],
             "verification": t.get("verification", {}), "type": "edition"}
            for t in bundle.get("tables", [])
        ]
        if source.get("table"):
            snapshot = source.get("table_snapshot", {})
            tables.append({"name": source["table"], "title": source["table"], "type": "projection",
                           "rows": snapshot.get("row_count", len(source.get("records", []))),
                           "headers": {col: col for col in source["columns"] if col not in {"id", "locator"}}})
        reviewed = audit["sources"].get(key)
        if reviewed and reviewed["release"] != source["release"]:
            reviewed = None
        records.append({
            **metadata,
            **{field: source[field] for field in ("id", "title", "type", "publisher", "url", "release", "period",
                                                 "geography", "description", "license", "reuse_url", "limitations",
                                                 "compatible_releases") if field in source},
            "status": coverage["status"], "coverage_scope": coverage.get("coverage_scope"),
            "sections": len(source.get("passages", [])), "pages": coverage.get("pages"),
            "limitations": list(dict.fromkeys([*coverage.get("gaps", []), *source.get("limitations", [])])),
            "components": tables, "attachments": bundle.get("attachments", []),
            "original": {k: original[k] for k in ("filename", "sha256", "bytes", "downloadable") if k in original},
            "original_download": bool(original and original.get("downloadable", True)),
            "audit": reviewed,
        })
    return {"pillars": taxonomy["pillars"], "categories": taxonomy["categories"],
            "catalogue_sha256": taxonomy["catalogue_sha256"], "audit_date": audit["date"],
            "sources": sorted(records, key=lambda row: (row["title"].casefold(), row["id"]))}
