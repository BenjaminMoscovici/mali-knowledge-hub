"""Compare published Canon packages with their exact originals and record remaining limits."""

import argparse
from collections import Counter
from contextlib import closing
import csv
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from knowledge import Knowledge
from source_coverage import manifest_coverage

XML_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def original_paths(folders):
    paths = {}
    for folder in folders:
        for path in folder.iterdir():
            if path.is_file():
                with path.open("rb") as raw:
                    paths[hashlib.file_digest(raw, "sha256").hexdigest()] = path
    return paths


def compare_delimited(path, table, uri):
    with path.open(encoding="utf-8-sig", newline="") as file, closing(sqlite3.connect(uri, uri=True)) as db:
        headers = [row[1] for row in db.execute(f'PRAGMA table_info("{table["name"]}")') if row[1] in table["headers"]]
        try:
            dialect = csv.Sniffer().sniff(file.read(16384), delimiters=",;\t")
        except csv.Error:
            dialect = "excel" if Path(table["title"]).suffix != ".tsv" else "excel-tab"
        file.seek(0)
        original = csv.reader(file, dialect, strict=True)
        original_headers = next(original)
        if original_headers != [table["headers"][key] for key in headers[:len(original_headers)]]:
            raise ValueError("Original delimited header differs from packaged header")
        keys = ",".join(f'"{field}"' for field in headers)
        output = db.execute(f'SELECT {keys} FROM "{table["name"]}" ORDER BY CAST(id AS INTEGER)')
        absent = object()
        for line, (source, published) in enumerate(zip_longest(original, output, fillvalue=absent), 2):
            if source is absent or published is absent or tuple(source) != published[:len(source)] or any(
                    cell is not None for cell in published[len(source):]):
                raise ValueError(f"Published row disagrees with original delimited row {line}")
    return f"All {table['row_count']:,} delimited rows reconciled to original cell values."


def compare_workbook(path, bundle, snapshots):
    from openpyxl import load_workbook
    from openpyxl.utils.cell import coordinate_from_string, column_index_from_string
    from scripts.build_edition import MAX_CELLS, safe_cell
    from scripts.workbook_cells import populated_rows
    from scripts.workbook_structure import inventory, unresolved_formulas
    audited = []
    with path.open("rb") as file, closing(load_workbook(file, read_only=True, data_only=False, keep_links=False)) as workbook:
        tab = {table["title"]: table for table in bundle["tables"]}
        attachments = {a["name"]: a["status"] for a in bundle.get("attachments", [])}
        for sheet in workbook:
            label = bundle["original"]["filename"] + " / " + sheet.title
            original_rows = set()
            widest = 0
            if label in tab:
                with sheet._get_source() as src:
                    for _, cell in ET.iterparse(src, events=["end"]):
                        if cell.tag != XML_NS + "c":
                            continue
                        inline = cell.find(XML_NS + "is")
                        if (cell.find(XML_NS + "f") is not None or cell.findtext(XML_NS + "v")
                                or (inline is not None and "".join(inline.itertext()))):
                            column, row = coordinate_from_string(cell.attrib["r"])
                            original_rows.add(row)
                            widest = max(widest, column_index_from_string(column))
                        cell.clear()
                table = tab[label]
                _, uri = snapshots[table["name"]]
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    ordered = [col[1] for col in db.execute(f'PRAGMA table_info("{table["name"]}")') if col[1] in table["headers"]]
                    select = ",".join(f'"{col}"' for col in ordered)
                    records = {int(row[0]): row[1:] for row in db.execute(f'SELECT id,{select} FROM "{table["name"]}"')}
                if original_rows - records.keys() - {table["header_row"]} or len(ordered) < widest:
                    raise ValueError(f"Published worksheet omits original row or column locators on {sheet.title}")
                for row, cells in populated_rows(sheet, cached=True):
                    if row == table["header_row"]:
                        if any(table["headers"][ordered[cell["column"] - 1]] != str(safe_cell(cell["value"])) for cell in cells):
                            raise ValueError(f"Published headers differ from {sheet.title}, row {row}")
                        continue
                    for cell in cells:
                        index = cell["column"] - 1
                        value = safe_cell(cell["value"])
                        if table["columns"][ordered[index]] == "TEXT" and value is not None:
                            value = str(value)
                        if records[row][index] != value:
                            raise ValueError(f"Published cell differs from {sheet.title}, row {row}, column {index + 1}")
                audited.append(sheet.title)
            elif attachments.get(label) != "empty_sheet" and attachments.get(sheet.title) != "original_only":
                raise ValueError(f"No disposition for worksheet {sheet.title}")
    metadata_rows, formula_offsets = 0, 0
    with ZipFile(path) as archive:
        object_tables = [table for table in bundle["tables"] if "original_xml_part" in table["columns"]]
        for table in object_tables:
            _, uri = snapshots[table["name"]]
            with closing(sqlite3.connect(uri, uri=True)) as db:
                parts = db.execute(f'SELECT original_xml_part, count(*) FROM "{table["name"]}" GROUP BY 1').fetchall()
                if any(sum(1 for _ in ET.fromstring(archive.read(part)).iter()) != count for part, count in parts):
                    raise ValueError("Workbook object node totals disagree with original XML")
        for table in (part for part in bundle["tables"] if "workbook_part" in part["columns"]):
            expected, caches = inventory(archive, MAX_CELLS)
            _, uri = snapshots[table["name"]]
            with closing(sqlite3.connect(uri, uri=True)) as db:
                fields = ",".join(row[1] for row in db.execute(f'PRAGMA table_info("{table["name"]}")')
                                  if row[1] in table["headers"])
                records = {row[0]: list(row[1:]) for row in db.execute(f'SELECT id,{fields} FROM "{table["name"]}"')}
            if records != {key: [safe_cell(value) for value in values] for key, values in expected}:
                raise ValueError("Published workbook and worksheet metadata differs from original XML")
            if table["verification"]["original_formula_caches"] != caches:
                raise ValueError("Published formula cache counts disagree with original XML")
            metadata_rows += len(records)
        for table in (part for part in bundle["tables"] if "original_cache_status" in part["columns"]):
            expected = dict(unresolved_formulas(archive))
            _, uri = snapshots[table["name"]]
            with closing(sqlite3.connect(uri, uri=True)) as db:
                fields = ",".join(row[1] for row in db.execute(f'PRAGMA table_info("{table["name"]}")')
                                  if row[1] in table["headers"])
                records = {row[0]: list(row[1:]) for row in db.execute(f'SELECT id,{fields} FROM "{table["name"]}"')}
            if records != expected:
                raise ValueError("Formula gaps and errors differ from the original OOXML cells")
            formula_offsets += len(records)
    return (f"Workbook reconciled: {len(audited)} sheets checked against original row and column coordinates and populated values; "
            f"{len(object_tables)} object inventories and {metadata_rows:,} workbook or worksheet metadata nodes checked."
            + (f" {formula_offsets:,} missing or errored formula caches matched to their original cells." if formula_offsets else ""))


def compare_json(path, bundle, snapshots):
    original = json.loads(path.read_bytes())
    metadata, records = original if len(original) == 2 and isinstance(original[1], list) else ({}, original)
    by_name = {table["title"]: table for table in bundle["tables"]}
    rows = by_name["API response records"]
    _, uri = snapshots[rows["name"]]
    column = next(k for k, label in rows["headers"].items() if label == "Original JSON record")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        exposed = [json.loads(row[0]) for row in db.execute(f'SELECT "{column}" FROM "{rows["name"]}" ORDER BY CAST(id AS INT)')]
    if exposed != records:
        raise ValueError("Native API records differ from the original response")
    if metadata:
        from scripts.build_edition import safe_cell
        table = by_name["API response metadata"]
        _, uri = snapshots[table["name"]]
        with closing(sqlite3.connect(uri, uri=True)) as db:
            exposed = dict(db.execute(f'SELECT field, value FROM "{table["name"]}"'))
        expected = {field: safe_cell(value) for field, value in metadata.items()}
        if table["columns"]["value"] == "TEXT":
            expected = {field: str(value) if value is not None else None for field, value in expected.items()}
        if exposed != expected:
            raise ValueError("Native API response metadata differs from the original")
    return f"All {len(records):,} API objects and {len(metadata)} response metadata fields checked against the original."


def audit_edition(knowledge, source, original, screen):
    key = source["id"]
    bundle = source.get("edition_snapshot", {})
    document = source.get("document_snapshot", {})
    coverage = manifest_coverage(source)
    checks = []
    if original is not None:
        origin = "Original bytes match the registered SHA-256."
    elif screen == "checksum_differs":
        origin = "The publisher response differed from the checksum of this edition."
    elif screen == "origin_unavailable":
        origin = "The registered original could not be retrieved during screening."
    else:
        origin = "Exact original bytes were unavailable for this audit."
    next_needed = ""
    if original and (bundle or document):
        if bundle:
            checks.append(f"{len(bundle['tables'])} edition tables passed schema, row-count and checksum checks.")
        with original.open("rb") as file:
            is_pdf = file.read(5) == b"%PDF-"
        if is_pdf:
            pdfinfo = subprocess.run(["pdfinfo", str(original)], check=True, capture_output=True, text=True, timeout=15).stdout
            pages = int(next(line.split()[-1] for line in pdfinfo.splitlines() if line.startswith("Pages:")))
            if document:
                if document.get("pages") != pages:
                    raise ValueError("Published PDF page count differs from the original")
                searchable = {p["page"] for p in source.get("passages", []) if p["kind"] == "original_passage"}
                if len(searchable) + document.get("blank_pages", 0) != pages:
                    checks.append(f"{pages - len(searchable)} physical PDF pages have no searchable section. Review the original.")
                checks.append(f"Independent PDF page count: {pages}. Indexed text appears on {len(searchable)} physical pages.")
                if verification := bundle.get("document_verification"):
                    if verification["physical_pages"] != pages:
                        raise ValueError("PDF verification receipt differs from the original page count")
                    checks.append(verification["method"] + f" across {pages} original pages.")
                    reviewed = verification.get("decorative_layout_pages", [])
                    grids = verification.get("verified_grid_pages", [])
                    if reviewed:
                        checks.append(f"Visual review found only non-content design elements on PDF pages {ranges(reviewed)}.")
                    if grids:
                        checks.append(f"All material grids visually inventoried and positionally reconciled on PDF pages {ranges(grids)}.")
                    if marks := verification.get("verified_text_markups"):
                        checks.append(f"{marks} PDF text markups checked against both original PDF object readers.")
            if added := document.get("verified_ocr_lines_added"):
                lines = [p for p in source.get("passages", []) if " · verified OCR " in p["locator"]]
                if len(lines) != added or any(not 1 <= p["page"] <= pages for p in lines):
                    raise ValueError("Published optical line locators or count disagree")
                checks.append(f"{added:,} additional searchable lines agreed across Tesseract and PP-OCR on rendered original pages.")
            for table in bundle.get("tables", []):
                verification = table.get("verification", {})
                if trial := verification.get("spatial_inventory"):
                    summary = sum(item["verified"] + item["blank"] for item in trial.values())
                    if summary != table["row_count"] or any(not 1 <= int(p) <= pages for p in trial):
                        raise ValueError("Physical PDF grid inventory disagrees with table rows or pages")
                    checks.append(f"{summary:,} geometrically located PDF grid cells reconciled to original readers, including verified blanks.")
                if "physical_pages_checked" in verification:
                    spans = verification["page_inventory"]
                    enumerated = [p for span in spans for p in range(span["first"], span["last"] + 1)]
                    if enumerated != list(range(1, pages + 1)):
                        raise ValueError("Table audit does not account for each physical PDF page")
                    checks.append(f"All {pages} PDF pages have an extraction disposition in the row audit.")
        if bundle:
            filename = Path(bundle["original"]["filename"])
            suffix = filename.suffix.lower()
            if suffix in {".csv", ".tsv"} and len(bundle["tables"]) == 1:
                table = bundle["tables"][0]
                _, uri = knowledge.edition_tables[key][table["name"]]
                checks.append(compare_delimited(original, table, uri))
            elif suffix == ".xlsx":
                checks.append(compare_workbook(original, bundle, knowledge.edition_tables[key]))
            elif suffix == ".json":
                checks.append(compare_json(original, bundle, knowledge.edition_tables[key]))
            elif suffix in {".tif", ".tiff"}:
                from scripts.raster_cells import compare
                metadata, _ = compare(original.read_bytes(), knowledge.directory, source, bundle["rights"]["raster_fields"])
                checks.append(f"Checked every raster position: {metadata['valid_cells']:,} valid cells and {metadata['nodata_cells']:,} NoData positions.")
            elif suffix == ".zip":
                with ZipFile(original) as zipfile:
                    members = {f.filename for f in zipfile.infolist() if not f.is_dir()}
                if members != {a["name"] for a in bundle["attachments"]}:
                    raise ValueError("Published attachment inventory differs from original ZIP members")
                checks.append(f"All {len(members)} original archive members are represented in the inventory.")
    if coverage["status"] != "complete":
        if bundle.get("rights", {}).get("scope") == "data_only":
            next_needed = "Reuse is limited to specified factual data. The publisher retains the original and other material."
        elif bundle:
            next_needed = "The exact original is available. Remaining extraction, layout or attachment gaps are listed below."
        elif original:
            next_needed = "Confirm reuse for the whole artifact and verify any components beyond the published excerpts or tables."
        else:
            next_needed = "Obtain the checksum-matched edition, then verify reuse and compare the published components."
    return {"release": source["release"], "status": coverage["status"], "original_check": origin,
            "checks": checks, "next_needed": next_needed}


def ranges(pages):
    spans = []
    for page in sorted(set(pages)):
        if spans and page == spans[-1][-1] + 1:
            spans[-1][-1] = page
        else:
            spans.append([page, page])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in spans)


def blocked_action(source, cause):
    publisher = source["publisher"]
    if cause == "Original unavailable":
        return (f"Request the registered edition from {publisher} via a stable archive or direct file. "
                f"Verify SHA-256 {source['upstream_checksum']} before resuming rights and content review.")
    if cause == "Checksum mismatch":
        return (f"Ask {publisher} for the archived edition or snapshot with SHA-256 {source['upstream_checksum']}. "
                "If the publisher can supply only a revised release, register it as a new edition with its own date and checksum.")
    if cause == "Data-only reuse":
        return (f"Request a dated, attributable machine-readable export of the complete factual dataset from {publisher}, "
                "with its data licence and field definitions. For whole-work coverage, obtain an explicit reuse grant "
                "for this edition and any third-party components.")
    return (f"Ask {publisher} or the named rights holder to identify the reuse terms for this exact edition, "
            "including annexes, images and third-party material. A dated grant or separately licensed publisher edition is needed.")


def disposition(source, audit, recovery, pdf, extraction, review):
    bundle = source.get("edition_snapshot", {})
    evidence = []
    registered = source.get("upstream_checksum")
    scope = bundle.get("rights", {}).get("scope")
    if audit["status"] == "complete" and recovery.get("status") == "exact" and not audit.get("verification_failed"):
        return {"outcome": "complete", "blocker_category": None, "details": []}
    if recovery.get("status") != "exact":
        cause = "Checksum mismatch" if recovery.get("status") == "changed" else "Original unavailable"
        evidence.append(f"Registered SHA-256: {registered}.")
        for attempt in recovery.get("attempts", []):
            if attempt.get("sha256"):
                evidence.append(f"HTTP {attempt['http']} returned {attempt['bytes']:,} bytes with SHA-256 {attempt['sha256']}.")
            else:
                evidence.append(f"Retrieval attempt: {attempt.get('error') or 'HTTP ' + str(attempt.get('http'))}.")
        return {"outcome": "blocked", "blocker_category": cause, "details": evidence,
                "next_action": blocked_action(source, cause)}
    if extraction.get("cells"):
        evidence.append(f"{extraction['cells']:,} additional verified PDF table cells are available as structured records.")
    evidence.extend(extraction.get("ruled", {}).get("attempt_gaps", []))
    optical = extraction.get("optical", {})
    if optical.get("scanned_pages"):
        evidence.append(f"Scanned layout review found {optical['scanned_pages']} candidate image-bearing pages, checked "
                        f"{optical['optical_pages_checked']} with cropped OCR, and held {optical.get('unresolved_rows', 0)} "
                        f"candidate rows. {optical.get('without_usable_positioned_text', 0)} pages lacked comparable "
                        f"positioned text, {optical.get('candidate_pages_not_ocr_checked', 0)} candidate pages remained outside "
                        f"the OCR budget, and {optical.get('ocr_errors', 0)} groups could not be read by OCR.")
    if extraction.get("reason"):
        evidence.append(f"Component recovery held: {extraction['reason']}.")
    if scope != "whole_work":
        cause = "Data-only reuse" if scope == "data_only" else "Whole-work reuse unverified"
        evidence.insert(0, review or f"Recorded reuse scope: {source.get('license') or 'no whole-work grant on record'}.")
        if extraction.get("outcome") == "no_corroborated_groups":
            evidence.append("The bounded unruled-table pass found no additional groups corroborated by both PDF readers.")
        return {"outcome": "blocked", "blocker_category": cause, "details": evidence,
                "next_action": blocked_action(source, cause)}
    for kind, pages in pdf.get("page_findings", {}).items():
        evidence.append(f"{kind.capitalize()} on {len(pages)} original PDF pages ({ranges(pages)}).")
    if audit.get("verification_failed"):
        evidence.append(audit["next_needed"])
    for table in bundle.get("tables", []):
        if caches := table.get("verification", {}).get("original_formula_caches"):
            evidence.append(f"The original workbook has {caches['missing']:,} formulas without a cached value and "
                            f"{caches['error']:,} with an error cache. The edition preserves the formulas and the "
                            f"{caches['present']:,} usable publisher caches.")
        if errors := table.get("verification", {}).get("original_error_codes"):
            evidence.append("Original Excel error caches: " + ", ".join(f"{name} ({count})" for name, count in sorted(errors.items())) + ".")
    if pdf.get("embedded_files"):
        evidence.append(f"{pdf['embedded_files']} embedded PDF files require separate verification.")
    if pdf.get("error"):
        evidence.append(pdf["error"])
    if extraction.get("candidate_disagreements"):
        evidence.append(f"{extraction['candidate_disagreements']} unruled groups were held after cell comparison.")
    if review:
        evidence.append(review)
    return {"outcome": "partial", "blocker_category": "Extraction or verification", "details": evidence}


def run(manifests, canon, cache, screening, audit_date, output, recovery=None, pdf_audit=None,
        extraction_audit=None, reuse_review=None):
    knowledge = Knowledge(canon, releases=json.loads(manifests.read_text()))
    originals = original_paths([canon / "originals", *cache])
    screen = {r["source_id"]: r["outcome"] for r in json.loads(screening.read_text())}
    recovered = {r["id"]: r for r in json.loads(recovery.read_text())} if recovery else {}
    pdfs = json.loads(pdf_audit.read_text()) if pdf_audit else {}
    extraction = json.loads(extraction_audit.read_text()) if extraction_audit else {}
    notes = json.loads(reuse_review.read_text()) if reuse_review else {}
    result = {}
    issues = []
    for key, source in sorted(knowledge.sources.items()):
        original = originals.get(source.get("upstream_checksum"))
        check = screen.get(key)
        if key in recovered:
            check = {"changed": "checksum_differs", "unavailable": "origin_unavailable"}.get(recovered[key]["status"], check)
        try:
            result[key] = audit_edition(knowledge, source, original, check)
        except (OSError, ValueError, KeyError, csv.Error, subprocess.SubprocessError) as error:
            result[key] = {"release": source["release"], "status": manifest_coverage(source)["status"],
                           "original_check": "Independent verification needs review.", "checks": [],
                           "next_needed": str(error)[:240], "verification_failed": True}
            issues.append(key)
        if key in recovered:
            result[key].update(disposition(source, result[key], recovered[key], pdfs.get(key, {}),
                                           extraction.get(key, {}), notes.get(key)))
    output.write_text(json.dumps({"date": audit_date, "sources": result}, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"sources": len(result), "coverage": Counter(r["status"] for r in result.values()),
                      "outcomes": Counter(r.get("outcome", r["status"]) for r in result.values()),
                      "blockers": Counter(r.get("blocker_category") for r in result.values()),
                      "original_checks": Counter(r["original_check"] for r in result.values()),
                      "issues": issues}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("manifests", "canon", "screening", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--cache", type=Path, action="append", default=[])
    parser.add_argument("--audit-date", required=True)
    for optional in ("recovery", "pdf-audit", "extraction-audit", "reuse-review"):
        parser.add_argument("--" + optional, type=Path)
    run(**vars(parser.parse_args()))
