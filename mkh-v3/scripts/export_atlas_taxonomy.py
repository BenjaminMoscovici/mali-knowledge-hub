"""Export public classification and edition metadata for active V3.1 source IDs."""

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

CATALOGUE = Path(__file__).resolve().parents[1] / "research" / "catalogue.json"


def export(database, manifests, adjustments):
    digest = hashlib.file_digest(database.open("rb"), "sha256").hexdigest()
    if digest != json.loads(CATALOGUE.read_text())["sha256"]:
        raise ValueError("The database does not match the imported Round 3 catalogue")
    result = {}
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        db.row_factory = sqlite3.Row
        for source in manifests:
            native = source["id"]
            registered = source.get("research", {})
            logical = registered.get("logical_source_id")
            anchor = registered.get("anchor_release_id")
            if not logical or not db.execute("SELECT 1 FROM source WHERE id=?", (logical,)).fetchone():
                continue
            category_ids = [row[0] for row in db.execute(
                "SELECT DISTINCT f.category FROM source_family sf JOIN family f ON f.id=sf.family "
                "WHERE sf.source=? ORDER BY f.category", (logical,))]
            fallback = adjustments.get(native, {})
            overridden = bool(fallback and not category_ids)
            edition = db.execute(
                "SELECT id,title,edition,publication_date,effective_date,reference_period,format,language "
                "FROM release WHERE source=? AND id=?", (logical, anchor)).fetchone()
            names = db.execute(
                "SELECT DISTINCT i.name_as_reported AS name, si.role FROM source_institution si "
                "JOIN institution i ON si.institution=i.id WHERE si.source=? ORDER BY 1,2", (logical,))
            classifications = [dict(row) for row in db.execute(
                "SELECT document_taxonomy.id,document_taxonomy.label FROM source_content "
                "JOIN document_taxonomy ON document_taxonomy.id=source_content.subcategory "
                "WHERE source_content.source=? ORDER BY 1", (logical,))]
            related = [dict(row) for row in db.execute(
                "SELECT r.id,r.title,r.edition,r.publication_date,r.reference_period,r.format,r.version_status "
                "FROM version_relation v JOIN release r "
                "ON r.id=CASE WHEN v.earlier=? THEN v.later ELSE v.earlier END "
                "WHERE (v.earlier=? OR v.later=?) AND r.source=? ORDER BY r.publication_date DESC,r.id",
                (anchor, anchor, anchor, logical))]
            result[native] = {
                "logical_source_id": logical, "categories": category_ids or fallback.get("categories", []),
                "classification_basis": fallback.get("basis") if overridden else "Round 3 source families",
                "anchor": dict(edition) if edition else {}, "institutions": [dict(row) for row in names],
                "document_types": classifications, "related_editions": related,
            }
        pillars = [dict(row) for row in db.execute("SELECT * FROM pillar ORDER BY id")]
        categories = [dict(row) for row in db.execute("SELECT * FROM category ORDER BY id")]
        if len(pillars) != 5 or len(categories) != 23:
            raise ValueError("Unexpected Round 3 taxonomy")
    return {"catalogue_sha256": digest, "pillars": pillars, "categories": categories, "sources": result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("database", "manifests", "adjustments", "output"):
        parser.add_argument(field, type=Path)
    args = parser.parse_args()
    data = export(args.database, json.loads(args.manifests.read_text()), json.loads(args.adjustments.read_text()))
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
