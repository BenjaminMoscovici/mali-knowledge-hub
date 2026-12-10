"""Edition-level publication coverage. Legacy releases carry no whole-source claim."""
from pathlib import Path
from contextlib import closing
import hashlib
import re
import sqlite3

from disk_tables import open_snapshot

DIGEST = re.compile(r"[a-f0-9]{64}\Z")
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
MAX_BYTES = 90_000_000


def manifest_coverage(source, detail=False, offset=None):
    bundle = source.get("edition_snapshot")
    doc = source.get("document_snapshot", {})
    if source["type"] == "metadata":
        return {"status": "metadata_only", "gaps": ["No content has been approved for this edition."]}
    if bundle:
        tables = bundle["tables"]
        counts = {"tables": len(tables), "rows": sum(t["row_count"] for t in tables),
                  "sections": doc.get("sections", 0), "pages": doc.get("pages")}
        out = {"status": "partial" if bundle["gaps"] else "complete",
               "coverage_scope": ("Verified source data under component-only reuse terms"
                                  if bundle["rights"]["scope"] == "data_only" else "Exact original file of the registered edition"),
               **counts}
        if detail:
            selected = tables if offset is None else tables[offset:offset + 8]
            out.update(original=bundle["original"], tables=selected, table_count=len(tables), gaps=bundle["gaps"],
                       rights=bundle["rights"], attachments=bundle.get("attachments", []))
            if bundle.get("document_verification"):
                out["document_verification"] = bundle["document_verification"]
            if offset is not None:
                out["next_offset"] = offset + len(selected) if offset + len(selected) < len(tables) else None
        elif bundle["gaps"]:
            out["gaps"] = bundle["gaps"][:2]
        return out
    table = source.get("table_snapshot", {})
    counts = {"tables": int(bool(source.get("table"))),
              "rows": table.get("row_count", len(source.get("records", []))),
              "sections": doc.get("sections", len(source.get("passages", []))),
              "pages": doc.get("pages")}
    gaps = ["Whole-edition coverage is unverified. Only the listed text, tables or series are available."]
    if doc:
        gaps = ["The packaged text is searchable. Coverage of original files, visual content and attachments is unverified."]
    return {"status": "partial", **counts, "gaps": gaps}


def edition_original(directory, source):
    original = source["edition_snapshot"]["original"]
    return Path(directory) / "originals" / original["sha256"]


def load_edition(directory, source):
    b = source["edition_snapshot"]
    o = b["original"]
    r = b["rights"]
    if (b["schema"] != 1 or not DIGEST.fullmatch(o["sha256"]) or o["sha256"] != source.get("upstream_checksum")
            or r["scope"] not in {"whole_work", "data_only"} or r["source_id"] != source["id"]
            or r["upstream_sha256"] != o["sha256"] or r["reuse_url"] != source.get("reuse_url")
            or r["reuse_sha256"] != source.get("reuse_evidence_sha256")
            or not DIGEST.fullmatch(r["reuse_sha256"]) or not r["basis"]
            or not isinstance(o["filename"], str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,140}", o["filename"])
            or type(o["bytes"]) is not int or not 1 <= o["bytes"] <= MAX_BYTES
            or not isinstance(b["gaps"], list)
            or not all(isinstance(x, str) and 1 <= len(x) <= 500 for x in b["gaps"])):
        raise ValueError("Invalid edition coverage or rights receipt")
    p = edition_original(directory, source)
    if r["scope"] == "whole_work":
        if o.get("downloadable", True) is not True or p.stat().st_size != o["bytes"]:
            raise ValueError("Edition original size or availability mismatch")
        with p.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != o["sha256"]:
                raise ValueError("Edition original checksum mismatch")
    elif (o.get("downloadable") is not False or not b["gaps"]
          or not (r.get("reviewed_layout") or r.get("verified_grids") is True)):
        raise ValueError("Data-only coverage must keep the original private and declare its scope")
    tables = {}
    for table in b["tables"]:
        name, digest = table["name"], table["sha256"]
        verification = table.get("verification", {})
        if (not IDENTIFIER.fullmatch(name) or name in tables or not DIGEST.fullmatch(digest)
                or not {"id", "locator"} <= table["columns"].keys()
                or any(verification[field] != table["row_count"] for field in ("verified_rows", "verified_cells")
                       if field in verification)
                or not all(IDENTIFIER.fullmatch(key) and kind in {"TEXT", "INTEGER", "REAL"}
                           for key, kind in table["columns"].items())):
            raise ValueError("Invalid edition table metadata")
        uri = open_snapshot(Path(directory) / "edition-tables" / (digest + ".sqlite.gz"), digest)
        with closing(sqlite3.connect(uri, uri=True)) as db:
            cols = {row[1]: row[2] for row in db.execute(f'PRAGMA table_info("{name}")')}
            if cols != table["columns"] or db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] != table["row_count"]:
                raise ValueError("Edition table contents do not match its coverage receipt")
        tables[name] = (table, uri)
    if not tables and not source.get("document_snapshot"):
        raise ValueError("An edition package must provide at least one approved searchable component")
    return tables
