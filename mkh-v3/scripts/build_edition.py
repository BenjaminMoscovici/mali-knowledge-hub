"""Build content-addressed Canon editions from exact originals and whole-work receipts."""

import argparse
from contextlib import closing
import csv
import hashlib
import io
from itertools import groupby
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import unicodedata
from xml.etree import ElementTree
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.pack_table import build_snapshot
from source_coverage import MAX_BYTES
from knowledge import json_text

MAX_CELLS = 8_000_000


def checksum(raw):
    return hashlib.sha256(raw).hexdigest()


def write_asset(folder, raw):
    folder.parent.mkdir(parents=True, exist_ok=True)
    if folder.exists():
        if folder.read_bytes() != raw:
            raise ValueError("An existing asset does not match its content address")
        return
    with tempfile.NamedTemporaryFile(dir=folder.parent, delete=False) as file:
        file.write(raw)
        stage = Path(file.name)
    stage.replace(folder)


def key(label, fallback):
    chars = unicodedata.normalize("NFKD", str(label)).encode("ascii", "ignore").decode().lower()
    value = re.sub(r"[^a-z0-9]+", "_", chars).strip("_")[:49]
    return value if re.match(r"[a-z]", value) else fallback


def safe_cell(value):
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return str(value).lower()
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return str(value)


class Package:
    def __init__(self, canon):
        self.canon = canon
        self.tables = []
        self.table_names = set()
        self.gaps = []
        self.attachments = []

    def store_table(self, label, headers, rows, header_at=1):
        headers = [str(x) if x is not None else "" for x in headers]
        rows = list(rows)
        width = max((len(row) for _, row in rows), default=len(headers))
        width = max(width, len(headers))
        if not width or width > 512 or len(rows) * width > MAX_CELLS:
            raise ValueError("Table exceeds full-edition packaging limits")
        headers.extend([""] * (width - len(headers)))
        name = "part_" + key(label, "table")
        if name in self.table_names:
            name += "_" + str(len(self.tables) + 1)
        self.table_names.add(name)
        used = {"id", "locator"}
        keys = []
        for i, heading in enumerate(headers, 1):
            field = key(heading, f"field_{i}")
            if field in used:
                field = f"{field}_{i}"
            while field in used:
                field += "_"
            used.add(field)
            keys.append(field)

        matrix = [(i, [safe_cell(v) for v in values] + [None] * (width - len(values))) for i, values in rows]
        types = [set() for _ in keys]
        for _, row in matrix:
            for i, value in enumerate(row):
                if value is not None:
                    types[i].add(type(value))
        columns = {"id": "TEXT", "locator": "TEXT"}
        for field, kinds in zip(keys, types, strict=True):
            columns[field] = "INTEGER" if kinds == {int} else "REAL" if kinds == {float} else "TEXT"
        def records():
            for n, row in matrix:
                fields = [str(v) if v is not None and columns[f] == "TEXT" else v for f, v in zip(keys, row, strict=True)]
                yield (str(n), f"{label} / row {n}", *fields)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "table.sqlite.gz"
            snapshot = build_snapshot({"table": name, "columns": columns, "dimensions": []}, records(), out)
            raw = out.read_bytes()
        write_asset(self.canon / "edition-tables" / (snapshot["sha256"] + ".sqlite.gz"), raw)
        self.tables.append({"name": name, "title": label, "header_row": header_at, "columns": columns,
                            "headers": dict(zip(keys, headers, strict=True)), "row_count": snapshot["row_count"],
                            "sha256": snapshot["sha256"]})

    def pdf_layout(self, raw, profile):
        from scripts.pdf_records import extract
        rows, checks = extract(raw, profile)
        self.store_table(profile["title"], ["PDF page", "Source line", "Source indent",
                                            *(f["name"] for f in profile["fields"])], rows, None)
        unresolved = sum(item["engine_disagreements"] + item["parse_rejections"] for item in checks)
        row_count = sum(item["verified_rows"] for item in checks)
        anchored = [item for item in checks if item["status"] == "header"]
        header_rows = sum(item["verified_rows"] for item in anchored)
        # Earlier receipts pin the reviewed header scope, not the complete PDF.
        if (profile.get("expected_rows", header_rows) != header_rows
                or profile.get("expected_pages", len(anchored)) != len(anchored)):
            raise ValueError("The reviewed header scope did not reproduce its expected page and row counts")
        admitted = [item for item in checks if item["status"] in {"header", "continuation"}]
        held = sum(item["held_rows"] for item in checks)
        self.tables[-1]["verification"] = {
            "method": "Whole-PDF page inventory and two-engine reconciliation of published rows",
            "physical_pages_checked": len(checks), "pages_checked": len(admitted),
            "header_pages": len(anchored), "continuation_pages": len(admitted) - len(anchored),
            "verified_rows": row_count, "held_rows": held, "unresolved_rows": unresolved,
            "first_pdf_page": admitted[0]["page"], "last_pdf_page": admitted[-1]["page"],
            "page_inventory": [
                {"status": group[0]["status"], "first": group[0]["page"], "last": group[-1]["page"]}
                for group in (list(pages) for _, pages in groupby(checks, key=lambda item: item["status"]))
            ],
        }
        if held:
            self.gaps.append(f"{held} matching rows on pages outside an anchored reviewed table were held for review.")
        if unresolved:
            self.gaps.append(f"{unresolved} candidate rows were held because parsing or cross-engine checks did not agree.")

    def verified_pdf_grids(self, raw, decimal_separator=None):
        from scripts.pdf_grid import extract
        tables, gaps = extract(raw)
        self.store_verified_grids(tables, gaps, decimal_separator)

    def store_verified_grids(self, tables, gaps, decimal_separator=None, *, title="Reconciled PDF table cells"):
        from scripts.pdf_records import field_value
        fields = ["Table locator", "PDF page", "Table row", "Table column", "Printed value"]
        numeric_fields = decimal_separator in {".", ","}
        if numeric_fields:
            fields.extend(["Numeric value", "Number notation"])

        def normalized():
            for label, rows, _ in tables:
                for locator, row in rows:
                    values = [label, *row]
                    if numeric_fields:
                        try:
                            numeric = (None if "\n" in row[-1] else
                                       field_value(row[-1], {"type": "decimal", "decimal_separator": decimal_separator}))
                        except ValueError:
                            numeric = None
                        notation = ("percent" if row[-1].endswith("%") else "number") if numeric is not None else None
                        values.extend([numeric, notation])
                    yield locator, values

        unresolved = sum(item[2] for item in tables)
        self.store_table(title, fields, normalized(), None)
        self.tables[-1]["verification"] = {
            "method": "Independent PDF word geometry reconciled for each published cell",
            "verified_cells": sum(len(rows) for _, rows, _ in tables), "unresolved_cells": unresolved,
            "source_tables": len(tables),
        }
        if unresolved:
            self.gaps.append(f"{unresolved} candidate cells were held because both PDF engines did not agree.")
        if gaps:
            self.gaps.append(f"{len(gaps)} additional page or table gaps are listed in the coverage inventory.")
            self.attachments.extend({"name": gap, "status": "unverified"} for gap in gaps)
        self.gaps.append("Only reconciled cells from detected grids are included. Table row and column refer to the original page layout.")

    def csv(self, label, raw, suffix):
        text = raw.decode("utf-8-sig")
        delimiter = "\t" if suffix == ".tsv" else ","
        try:
            dialect = csv.Sniffer().sniff(text[:16384], delimiters=",;\t")
            delimiter = dialect.delimiter
        except csv.Error:
            pass
        rows = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        headers = next(rows, None)
        if headers is None:
            raise ValueError("The delimited file is empty")
        self.store_table(label, headers, enumerate(rows, 2))

    def workbook(self, label, raw):
        from openpyxl import load_workbook
        from scripts.workbook_cells import sheet_contents
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if len(archive.infolist()) > 1000 or sum(f.file_size for f in archive.infolist()) > 4 * MAX_BYTES:
                raise ValueError("Workbook expands beyond the packaging budget")
            self.workbook_objects(label, archive)
        with closing(load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)) as book:
            for sheet in book:
                name = f"{label} / {sheet.title}"
                try:
                    values, formulas, occupied_cells = sheet_contents(sheet, MAX_CELLS)
                except ValueError as exc:
                    self.gaps.append(f"Sheet {sheet.title} was held. {exc}")
                    self.attachments.append({"name": sheet.title, "status": "original_only"})
                    continue
                if not values:
                    self.attachments.append({"name": name, "status": "empty_sheet"})
                    continue
                header_at, headers = values[0]
                self.store_table(name, headers, values[1:], header_at)
                missing = sum(f["cached_type"] in (None, "e") for f in formulas.values())
                self.tables[-1]["verification"] = {
                    "method": "Worksheet XML and typed reader occupied-cell reconciliation",
                    "occupied_cells": occupied_cells, "source_rows": len(values),
                    "formula_cells": len(formulas), "missing_or_error_cache_cells": missing,
                }
                if formulas:
                    self.store_table(name + " formulas", ["Excel row", "Excel column", "Formula",
                                      "Published cached value", "Published cache type"],
                                      ((f"{row}:{col}", [row, col, f["formula"], f["cached_value"], f["cached_type"]])
                                       for (row, col), f in sorted(formulas.items())), None)
                    if missing:
                        self.gaps.append(f"{name[:290]} has {missing} formula cells without a usable published cached value. No values were calculated.")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            self.workbook_structure(label, archive)

    def workbook_structure(self, label, archive):
        from scripts.workbook_structure import HEADERS, inventory

        rows, caches = inventory(archive, MAX_CELLS)
        if rows:
            self.store_table(label + " workbook and worksheet metadata", HEADERS, rows, None)
            self.tables[-1]["verification"] = {
                "method": "Workbook, styles and worksheet metadata matched to OOXML; cell contents stored separately",
                "verified_rows": len(rows), "original_formula_caches": caches,
            }

    def workbook_objects(self, label, archive):
        parts = [name for name in archive.namelist() if not name.endswith("/") and
                 name.startswith(("xl/charts/", "xl/drawings/", "xl/media/", "xl/tables/", "xl/connections.xml"))]
        # Structural parts expose chart caches, relationships and definitions without executing workbook formulas.
        if not parts:
            return
        rows = []
        for part in parts:
            if not part.endswith((".xml", ".rels")):
                self.attachments.append({"name": part, "status": "original_only"})
                continue
            root = ElementTree.fromstring(archive.read(part))
            stack = [(root, "/0", None)]
            while stack:
                node, path, parent = stack.pop()
                rows.append((f"{part}{path}", [part, path, parent, node.tag, dict(node.attrib), node.text, node.tail]))
                if len(rows) * 7 > MAX_CELLS:
                    raise ValueError("Workbook object inventory exceeds the packaging budget")
                stack.extend((child, f"{path}/{i}", path) for i, child in reversed(list(enumerate(node))))
            self.attachments.append({"name": part, "status": "searchable_tables"})
        if rows:
            self.store_table(label + " workbook objects", ["Original XML part", "Node path", "Parent path", "Qualified tag",
                                                             "Attributes JSON", "Text", "Tail text"], rows, None)
            self.tables[-1]["verification"] = {"method": "Every node and attribute of the registered workbook object parts",
                                               "verified_rows": len(rows)}
        if any(a["status"] == "original_only" and a["name"] in parts for a in self.attachments):
            self.gaps.append("Some binary workbook objects are available in the original file only.")

    def geojson(self, label, raw):
        obj = json.loads(raw)
        if obj.get("type") == "Feature":
            obj = {"type": "FeatureCollection", "features": [obj]}
        if obj.get("type") != "FeatureCollection" or not isinstance(obj.get("features"), list):
            raise ValueError("Only a GeoJSON Feature or FeatureCollection is supported")
        features = obj["features"]
        props = list(dict.fromkeys(prop for f in features for prop in (f.get("properties") or {})))
        rows = ((i, [f.get("id"), f.get("geometry"), f.get("properties"),
                     {k:v for k,v in f.items() if k not in {"id", "geometry", "properties", "type"}},
                     *[(f.get("properties") or {}).get(prop) for prop in props]])
                for i, f in enumerate(features, 1))
        self.store_table(label, ["feature_id", "geometry_json", "properties_json", "feature_metadata", *props], rows, None)
        metadata = {k:v for k,v in obj.items() if k != "features"}
        self.store_table(label + " metadata", ["field", "value"],
                         ((i, list(pair)) for i, pair in enumerate(metadata.items(), 1)), None)

    def members(self, raw):
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            files = [f for f in archive.infolist() if not f.is_dir()]
            if len(files) > 60 or len({f.filename for f in files}) != len(files) or sum(f.file_size for f in files) > MAX_BYTES:
                raise ValueError("Archive scope exceeds the packaging budget")
            for f in files:
                label = f.filename
                if len(label) > 180 or any(ord(c) < 32 for c in label):
                    raise ValueError("Invalid archive member locator")
                suffix = Path(label).suffix.lower()
                if suffix not in {".csv", ".tsv", ".xlsx", ".geojson"}:
                    self.attachments.append({"name": label, "status": "original_only"})
                    self.gaps.append(f"Archive member {label} is preserved in the original but has no native analytical representation.")
                    continue
                self.add_tables(label, archive.read(f), suffix)
                self.attachments.append({"name": label, "status": "searchable_tables"})

    def raster(self, raw, source, receipt):
        from scripts.raster_cells import compare

        metadata, native = compare(raw, self.canon, source, receipt["raster_fields"])
        snapshot = source["table_snapshot"]
        digest = snapshot["sha256"]
        write_asset(self.canon / "edition-tables" / (digest + ".sqlite.gz"), native.read_bytes())
        self.tables.append({
            "name": source["table"], "title": "Original raster cells with observations", "header_row": None,
            "columns": source["columns"], "headers": {name: name for name in source["columns"] if name not in {"id", "locator"}},
            "row_count": snapshot["row_count"], "sha256": digest,
            "verification": {"method": "Every cell, pixel centre and the implicit NoData mask compared with decoded GeoTIFF",
                             "verified_rows": snapshot["row_count"], "nodata_cells": metadata["nodata_cells"]},
        })
        self.store_table("Raster grid metadata and NoData reconstruction", ["Field", "Value"],
                         ((n, [field, value]) for n, (field, value) in enumerate(metadata.items(), 1)), None)

    def add_tables(self, label, raw, suffix):
        if suffix in {".csv", ".tsv"}:
            self.csv(label, raw, suffix)
        elif suffix == ".xlsx":
            self.workbook(label, raw)
        elif suffix == ".geojson":
            self.geojson(label, raw)
        elif suffix == ".json":
            self.json_records(raw)
        elif suffix == ".zip":
            self.members(raw)
        else:
            raise ValueError("No complete-file parser for this format")

    def json_records(self, raw):
        def unique(pairs):
            if len({key for key, _ in pairs}) != len(pairs):
                raise ValueError("Original JSON repeats an object key")
            return dict(pairs)

        payload = json.loads(raw, object_pairs_hook=unique)
        # Accept a record array, optionally preceded by a publisher metadata object.
        metadata, records = ({}, payload)
        if (isinstance(payload, list) and len(payload) == 2 and isinstance(payload[0], dict)
                and isinstance(payload[1], list)):
            metadata, records = payload
        if not isinstance(records, list) or not records or not all(isinstance(row, dict) for row in records):
            raise ValueError("JSON has no supported array of records")
        fields = list(dict.fromkeys(field for row in records for field in row))
        self.store_table("API response records", [*fields, "Original JSON record"],
                         ((n, [*(row.get(field) for field in fields), row]) for n, row in enumerate(records, 1)), None)
        self.tables[-1]["verification"] = {"method": "Original record count and complete JSON objects",
                                           "verified_rows": len(records)}
        if metadata:
            self.store_table("API response metadata", ["Field", "Value"],
                             ((n, [field, value]) for n, (field, value) in enumerate(metadata.items(), 1)), None)
            if type(metadata.get("pages")) is int and metadata["pages"] > 1:
                self.gaps.append(f"This original response is page {metadata.get('page')} of {metadata['pages']} API pages.")
            if type(metadata.get("total")) is int and metadata["total"] != len(records):
                self.gaps.append(f"The publisher reports {metadata['total']} records. This artifact contains {len(records)}.")

    def pdf_tables(self, raw):
        import fitz
        from subprocess import SubprocessError
        from scripts.pdf_grid import extract
        try:
            tables, gaps = extract(raw, include_text=True, require_tables=False)
        except (ValueError, SubprocessError) as exc:
            self.gaps.append(f"PDF grids could not be reconciled: {str(exc)[:330]}")
        else:
            if tables:
                self.store_verified_grids(tables, gaps)
            else:
                self.attachments.extend({"name": gap, "status": "unverified"} for gap in gaps)
        with fitz.open(stream=raw, filetype="pdf") as doc:
            self.attachments.extend({"name": name, "status": "original_only"} for name in doc.embfile_names())
        self.gaps.append("Automatic PDF text and table extraction does not establish complete visual or table-layout fidelity. Check the original pages and annexes.")

    def html_tables(self, raw, body_xpath=None):
        from lxml import html
        tree = html.fromstring(raw)
        bodies = tree.xpath(body_xpath) if body_xpath else (tree.xpath('//main|//*[@role="main"]') or tree.xpath('//article'))
        if len(bodies) != 1:
            raise ValueError("No unique published HTML body")
        for i, table in enumerate(bodies[0].xpath('.//table'), 1):
            rows = [[cell.text_content() for cell in row.xpath('./th|./td')] for row in table.xpath('./tr|./thead/tr|./tbody/tr|./tfoot/tr')]
            rows = [r for r in rows if r]
            if rows:
                self.store_table(f"HTML table {i}", rows[0], enumerate(rows[1:], 2))
        for ref in dict.fromkeys(bodies[0].xpath('.//a/@href')):
            if Path(ref.split("?", 1)[0].split("#", 1)[0]).suffix.lower() in {".pdf", ".xlsx", ".csv", ".zip", ".docx", ".geojson"}:
                self.attachments.append({"name": ref[:350], "status": "linked_release"})
        self.gaps.append("The HTML body and discovered tables are searchable. Linked releases, visual assets and rendered layout are outside this snapshot.")


def build_edition(source, filename, raw, receipt, terms, canon):
    digest = checksum(raw)
    scope = receipt["scope"]
    if (len(raw) > MAX_BYTES or not raw or not re.fullmatch(r"[a-zA-Z0-9._-]{1,140}", filename)
            or scope not in {"whole_work", "data_only"} or receipt["source_id"] != source["id"]
            or digest != receipt["upstream_sha256"] or digest != source.get("upstream_checksum")
            or receipt["reuse_url"] != source.get("reuse_url") or not receipt["basis"]
            or checksum(terms) != receipt["reuse_sha256"]):
        raise ValueError("The original and reuse terms receipt must match the registered edition")
    package = Package(canon)
    suffix = Path(filename).suffix.lower()
    result = dict(source)
    if scope == "data_only":
        if suffix != ".pdf" or not (receipt.get("reviewed_layout") or receipt.get("verified_grids") is True):
            raise ValueError("A data-only PDF requires an approved layout for factual records")
        if receipt.get("reviewed_layout"):
            package.pdf_layout(raw, receipt["reviewed_layout"])
        else:
            package.verified_pdf_grids(raw, receipt.get("decimal_separator"))
        package.gaps.append("Only the reviewed source data tables are included under this reuse permission. Original file and other content remain with the publisher.")
    elif suffix in {".pdf", ".html", ".htm"}:
        from scripts.build_document import build as build_document, publishable
        old_grant = source.get("document_snapshot", {}).get("rights")
        if old_grant not in (receipt, {k: v for k, v in receipt.items() if k != "original_filename"}):
            document = build_document({**source, "type": "document"}, raw, receipt, terms)
            result = publishable(source, document, receipt, canon)
        if suffix == ".pdf":
            package.pdf_tables(raw)
        else:
            package.html_tables(raw, receipt.get("body_xpath"))
    elif suffix in {".tif", ".tiff"}:
        package.raster(raw, source, receipt)
    else:
        package.add_tables(filename, raw, suffix)
    if not package.tables and not result.get("document_snapshot"):
        raise ValueError("No analytical components were captured")
    result["reuse_evidence_sha256"] = receipt["reuse_sha256"]
    result["license"] = receipt["basis"]
    original = {"sha256": digest, "filename": filename, "bytes": len(raw)}
    if scope == "data_only":
        original["downloadable"] = False
    bundle = {"schema": 1, "original": original,
              "rights": receipt, "tables": package.tables, "gaps": list(dict.fromkeys(package.gaps)),
              "attachments": package.attachments}
    if scope == "whole_work":
        write_asset(canon / "originals" / digest, raw)
    if source.get("edition_snapshot") == bundle and source.get("document_snapshot") == result.get("document_snapshot"):
        return source
    result["edition_snapshot"] = bundle
    result["release"] = packaged_release(result)
    result["compatible_releases"] = list(dict.fromkeys([*source.get("compatible_releases", []), source["release"]]))
    result["compatible_fingerprints"] = list(dict.fromkeys([*source.get("compatible_fingerprints", []),
                                                           checksum(json_text(source).encode())]))
    return result


def packaged_release(source):
    snapshot_digest = source.get("document_snapshot", {}).get("sha256")
    tag = checksum(json.dumps([source["edition_snapshot"], snapshot_digest],
                              sort_keys=True, ensure_ascii=False).encode())[:12]
    return source["release"].split(" · edition package ")[0][:106] + " · edition package " + tag


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "original", "receipt", "terms", "canon", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    result = build_edition(json.loads(args.manifest.read_text()), args.original.name, args.original.read_bytes(),
                           json.loads(args.receipt.read_text()), args.terms.read_bytes(), args.canon)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
