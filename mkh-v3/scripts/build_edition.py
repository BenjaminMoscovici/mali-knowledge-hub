"""Build content-addressed Canon editions from exact originals and whole-work receipts."""

import argparse
from contextlib import closing
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import signal
import sys
import tempfile
import unicodedata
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
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if len(archive.infolist()) > 1000 or sum(f.file_size for f in archive.infolist()) > 4 * MAX_BYTES:
                raise ValueError("Workbook expands beyond the packaging budget")
        with closing(load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)) as book:
            for sheet in book:
                if (sheet.max_row or 0) * (sheet.max_column or 0) > MAX_CELLS:
                    self.gaps.append(f"Sheet {sheet.title} exceeds the analytical processing limit and is preserved in the original.")
                    self.attachments.append({"name": sheet.title, "status": "original_only"})
                    continue
                rows = iter(sheet.rows)
                header = next(rows, ())
                name = f"{label} / {sheet.title}"
                cells = [c.value for c in header]
                values = []
                formulas = any(c.data_type == "f" for c in header)
                for i, row in enumerate(rows, 2):
                    vals = [c.value for c in row]
                    if any(v is not None for v in vals):
                        values.append((i, vals))
                    formulas |= any(c.data_type == "f" for c in row)
                if cells or values:
                    self.store_table(name, cells, values)
                else:
                    self.attachments.append({"name": name, "status": "empty_sheet"})
                if formulas:
                    self.gaps.append(f"{name[:290]} contains preserved formula text. Calculated workbook values have not been independently materialized.")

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

    def add_tables(self, label, raw, suffix):
        if suffix in {".csv", ".tsv"}:
            self.csv(label, raw, suffix)
        elif suffix == ".xlsx":
            self.workbook(label, raw)
        elif suffix == ".geojson":
            self.geojson(label, raw)
        elif suffix == ".zip":
            self.members(raw)
        else:
            raise ValueError("No complete-file parser for this format")

    def pdf_tables(self, raw):
        import fitz
        expired = False
        def timed_out(signum, frame):
            nonlocal expired
            expired = True
            raise TimeoutError("PDF table detection reached its processing limit")
        previous = signal.signal(signal.SIGALRM, timed_out)
        with fitz.open(stream=raw, filetype="pdf") as doc:
            last_checked = 0
            try:
                signal.alarm(8)
                for page in doc:
                    found = page.find_tables()
                    if expired:
                        raise TimeoutError("PDF table detection reached its processing limit")
                    if found is None:
                        self.gaps.append(f"PDF page {page.number + 1} could not be checked for structured tables.")
                        continue
                    for i, table in enumerate(found.tables, 1):
                        values = table.extract()
                        if values:
                            self.store_table(f"PDF p. {page.number + 1} table {i}", values[0], enumerate(values[1:], 2))
                    last_checked = page.number + 1
            except TimeoutError:
                self.gaps.append(f"PDF table detection reached its processing limit after page {last_checked} of {len(doc)}.")
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, previous)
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
    if (len(raw) > MAX_BYTES or not raw or not re.fullmatch(r"[a-zA-Z0-9._-]{1,140}", filename)
            or receipt["scope"] != "whole_work" or receipt["source_id"] != source["id"]
            or digest != receipt["upstream_sha256"] or digest != source.get("upstream_checksum")
            or receipt["reuse_url"] != source.get("reuse_url") or not receipt["basis"]
            or checksum(terms) != receipt["reuse_sha256"]):
        raise ValueError("The original and whole-work terms receipt must match the registered edition")
    package = Package(canon)
    suffix = Path(filename).suffix.lower()
    result = dict(source)
    if suffix in {".pdf", ".html", ".htm"}:
        from scripts.build_document import build as build_document, publishable
        old_grant = source.get("document_snapshot", {}).get("rights")
        if old_grant not in (receipt, {k: v for k, v in receipt.items() if k != "original_filename"}):
            document = build_document({**source, "type": "document"}, raw, receipt, terms)
            result = publishable(source, document, receipt, canon)
        if suffix == ".pdf":
            package.pdf_tables(raw)
        else:
            package.html_tables(raw, receipt.get("body_xpath"))
    else:
        package.add_tables(filename, raw, suffix)
    if not package.tables and not result.get("document_snapshot"):
        raise ValueError("No analytical components were captured")
    result["reuse_evidence_sha256"] = receipt["reuse_sha256"]
    result["license"] = receipt["basis"]
    bundle = {"schema": 1, "original": {"sha256": digest, "filename": filename, "bytes": len(raw)},
              "rights": receipt, "tables": package.tables, "gaps": list(dict.fromkeys(package.gaps)),
              "attachments": package.attachments}
    write_asset(canon / "originals" / digest, raw)
    if source.get("edition_snapshot") == bundle and source.get("document_snapshot") == result.get("document_snapshot"):
        return source
    result["edition_snapshot"] = bundle
    snapshot_digest = result.get("document_snapshot", {}).get("sha256")
    tag = checksum(json.dumps([bundle, snapshot_digest], sort_keys=True, ensure_ascii=False).encode())[:12]
    result["release"] = result["release"].split(" · edition package ")[0][:106] + " · edition package " + tag
    result["compatible_releases"] = list(dict.fromkeys([*source.get("compatible_releases", []), source["release"]]))
    result["compatible_fingerprints"] = list(dict.fromkeys([*source.get("compatible_fingerprints", []),
                                                           checksum(json_text(source).encode())]))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "original", "receipt", "terms", "canon", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    result = build_edition(json.loads(args.manifest.read_text()), args.original.name, args.original.read_bytes(),
                           json.loads(args.receipt.read_text()), args.terms.read_bytes(), args.canon)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
