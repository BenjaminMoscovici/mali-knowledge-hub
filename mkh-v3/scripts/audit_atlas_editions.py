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
    audited = []
    with closing(load_workbook(path.open("rb"), read_only=True, data_only=False, keep_links=False)) as workbook:
        tab = {table["title"]: table for table in bundle["tables"]}
        attachments = {a["name"]: a["status"] for a in bundle.get("attachments", [])}
        for sheet in workbook:
            label = bundle["original"]["filename"] + " / " + sheet.title
            original_rows = set()
            if label in tab:
                with sheet._get_source() as src:
                    for _, cell in ET.iterparse(src, events=["end"]):
                        if cell.tag != XML_NS + "c":
                            continue
                        inline = cell.find(XML_NS + "is")
                        if (cell.find(XML_NS + "f") is not None or cell.findtext(XML_NS + "v")
                                or (inline is not None and "".join(inline.itertext()))):
                            original_rows.add(int(cell.attrib["r"].lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")))
                        cell.clear()
                table = tab[label]
                _, uri = snapshots[table["name"]]
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    ids = {int(row[0]) for row in db.execute(f'SELECT id FROM "{table["name"]}"')}
                if original_rows - ids - {table["header_row"]}:
                    raise ValueError(f"Published worksheet omits original row locators on {sheet.title}")
                audited.append(sheet.title)
            elif attachments.get(label) != "empty_sheet" and attachments.get(sheet.title) != "original_only":
                raise ValueError(f"No disposition for worksheet {sheet.title}")
    return f"Workbook inventory reconciled: {len(audited)} data sheets checked against original worksheet XML."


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
            for table in bundle.get("tables", []):
                verification = table.get("verification", {})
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


def run(manifests, canon, cache, screening, audit_date, output):
    knowledge = Knowledge(canon, releases=json.loads(manifests.read_text()))
    originals = original_paths([canon / "originals", *cache])
    screen = {r["source_id"]: r["outcome"] for r in json.loads(screening.read_text())}
    result = {}
    issues = []
    for key, source in sorted(knowledge.sources.items()):
        try:
            result[key] = audit_edition(knowledge, source, originals.get(source.get("upstream_checksum")), screen.get(key))
        except (OSError, ValueError, KeyError, csv.Error, subprocess.SubprocessError) as error:
            result[key] = {"release": source["release"], "status": manifest_coverage(source)["status"],
                           "original_check": "Independent verification needs review.", "checks": [],
                           "next_needed": str(error)[:240]}
            issues.append(key)
    output.write_text(json.dumps({"date": audit_date, "sources": result}, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"sources": len(result), "coverage": Counter(r["status"] for r in result.values()),
                      "original_checks": Counter(r["original_check"] for r in result.values()),
                      "issues": issues}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("manifests", "canon", "screening", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--cache", type=Path, action="append", default=[])
    parser.add_argument("--audit-date", required=True)
    run(**vars(parser.parse_args()))
