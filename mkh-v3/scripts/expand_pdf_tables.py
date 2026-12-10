"""Add corroborated unruled PDF table groups to a checksum-pinned partial edition."""

from contextlib import closing
import re
import sqlite3

from disk_tables import open_snapshot
from knowledge import json_text
from scripts.build_edition import Package, checksum, packaged_release
from scripts.pdf_aligned_rows import extract


def expand(source, raw, receipt, canon, terms=None):
    digest = checksum(raw)
    existing = source.get("edition_snapshot", {})
    original = existing.get("original", {})
    scope = receipt["scope"]
    if (digest != source["upstream_checksum"] or receipt["upstream_sha256"] != digest
            or receipt["source_id"] != source["id"] or receipt["reuse_url"] != source["reuse_url"]
            or scope not in {"whole_work", "data_only"}
            or (existing and (receipt != existing["rights"] or original["sha256"] != digest))
            or (not existing and (scope != "data_only" or receipt.get("verified_grids") is not True
                                  or not terms or checksum(terms) != receipt["reuse_sha256"]))
            or (existing and not existing["gaps"])):
        raise ValueError("The PDF requires an exact incomplete edition and its matching terms receipt")
    covered = set()
    for table in existing.get("tables", []):
        if match := re.match(r"PDF p\. (\d+) table \d+", table["title"]):
            covered.add(int(match[1]))
        if "pdf_page" not in table["columns"]:
            continue
        uri = open_snapshot(canon/"edition-tables"/(table["sha256"]+".sqlite.gz"), table["sha256"])
        with closing(sqlite3.connect(uri, uri=True)) as db:
            covered.update(row[0] for row in db.execute(f'SELECT DISTINCT pdf_page FROM "{table["name"]}"'))
    tables, gaps = extract(raw, covered)
    if not tables:
        return None, gaps, len(covered)
    part = Package(canon)
    part.store_verified_grids(tables, gaps, title="Corroborated unruled PDF table cells")
    part.tables[0]["verification"]["method"] = "Repeated aligned measurement columns corroborated by two PDF readers"
    edition = dict(existing)
    if not edition:
        edition = {"schema": 1, "original": {"sha256": digest, "filename": receipt["original_filename"],
                    "bytes": len(raw), "downloadable": False}, "rights": receipt, "tables": [], "attachments": [],
                    "gaps": ["Reuse covers attributable factual data only. The original and other content remain with the publisher."]}
    if any(old["name"] == part.tables[0]["name"] for old in edition["tables"]):
        raise ValueError("This unruled component already exists")
    edition["tables"] = [*edition["tables"], *part.tables]
    edition["attachments"] = [*edition["attachments"], *part.attachments]
    edition["gaps"] = list(dict.fromkeys([*edition["gaps"], *part.gaps,
        "Unruled components expose verified cell groups. Remaining headers, complex spans and unverified layouts are unresolved."]))
    result = {**source, "reuse_evidence_sha256": receipt["reuse_sha256"], "license": receipt["basis"],
              "edition_snapshot": edition}
    result["release"] = packaged_release(result)
    result["compatible_releases"] = list(dict.fromkeys([*source.get("compatible_releases", []), source["release"]]))
    result["compatible_fingerprints"] = list(dict.fromkeys([*source.get("compatible_fingerprints", []),
                                                            checksum(json_text(source).encode())]))
    return result, gaps, len(covered)
