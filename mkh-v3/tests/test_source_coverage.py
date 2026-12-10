import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
import zipfile

import openpyxl

from knowledge import Evidence, Knowledge, KnowledgeError
from scripts.build_edition import build_edition
from scripts.pdf_dual_ocr import corroborate
from scripts.workbook_structure import unresolved_formulas
from spatial import locate_points


def make_source(raw, terms):
    digest = hashlib.sha256(raw).hexdigest()
    source = {"id": "test-inventory", "title": "Inventory", "type": "document", "review": "published",
              "publisher": "Fixture", "url": "https://example.org/inventory",
              "description": "Historical inventory", "release": "2021", "period": "2021",
              "geography": "National", "topics": [], "upstream_checksum": digest,
              "reuse_url": "https://example.org/terms"}
    rights = {"source_id": source["id"], "scope": "whole_work", "basis": "Fixture rights",
              "upstream_sha256": digest, "reuse_url": source["reuse_url"],
              "reuse_sha256": hashlib.sha256(terms).hexdigest()}
    return source, rights


class EditionCoverage(unittest.TestCase):
    def test_point_components_are_discoverable_with_no_title_match(self):
        raw = json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature",
            "geometry": {"type": "Point", "coordinates": [1.2, 2.3]},
            "properties": {"name": "Canal crossing", "x_coord": 1.2, "y_coord": 2.3}}]}).encode()
        terms = b"fixture licence"
        source, receipt = make_source(raw, terms)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(source, "sites.geojson", raw, receipt, terms, path)
            k = Knowledge(path, releases=[manifest])
            page = k.discover_components("unrelated wording", None, "points", 0)
            self.assertEqual(page["matching_total"], 1)
            self.assertEqual(page["components"][0]["point_columns"], ("x_coord", "y_coord"))
            table = page["components"][0]["table"]
            ledger = Evidence(k, False)
            item = k.query_component(source["id"], table, f'SELECT id,name,x_coord,y_coord FROM "{table}"', ledger)
            exhibit = k.present_points(item["id"], "Survey points", "name", "x_coord", "y_coord", ledger)
            self.assertEqual(exhibit["point_count"], 1)

    @unittest.skipUnless(importlib.util.find_spec("shapely"), "geometry engine required")
    def test_spatial_assignment_reports_overlaps_and_unmatched_points(self):
        def polygon(west, east):
            return {"type": "Polygon", "coordinates": [[[west, 0], [east, 0], [east, 2], [west, 2], [west, 0]]]}

        rows, summary = locate_points({"a": polygon(0, 2), "b": polygon(2, 4)}, [
            {"x": 1, "y": 1}, {"x": 2, "y": 1}, {"x": 5, "y": 1}, {"x": None, "y": 1},
        ], "y", "x")
        self.assertEqual([r["boundary_id"] for r in rows], ["a", None, None, None])
        self.assertEqual(summary, {"matched": 1, "outside": 1, "ambiguous": 1, "invalid_coordinates": 1})

    def test_api_original_fields_visible_under_dataset_discovery(self):
        observations = [{"value": None, "name": "first", "conditions": {"measure": "people"}},
                        {"value": 13, "name": "second", "conditions": {"measure": "people"}}]
        raw = json.dumps([{"page": 1, "pages": 2, "total": 3}, observations]).encode()
        terms = b"fixture licence"
        source, receipt = make_source(raw, terms)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(source, "response.json", raw, receipt, terms, path)
            k = Knowledge(path, releases=[manifest])
            self.assertEqual(k.source_page(source["id"], kind="dataset")["matching_total"], 1)
            coverage = k.inspect(source["id"])["coverage"]
            self.assertEqual(coverage["status"], "partial")
            table = coverage["tables"][0]["name"]
            result = k.query_component(source["id"], table, f'SELECT original_json_record FROM "{table}" ORDER BY id', Evidence(k, False))
            self.assertEqual([json.loads(r["original_json_record"]) for r in result["data"]["rows"]], observations)

    def test_component_profiles_reveal_repeated_labels_in_mixed_grain_table(self):
        raw = b"scope,amount\nCOUNTRY,12\nSITE River,3\nSITE Canal,4\nZONE East,9\nZONE West,3\n"
        terms = b"fixture licence"
        source, receipt = make_source(raw, terms)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(source, "sites.csv", raw, receipt, terms, path)
            k = Knowledge(path, releases=[manifest])
            component = k.discover_components("", source["id"], "table", 0)["components"][0]
            self.assertEqual(component["text_profiles"]["scope"], [
                {"prefix": "SITE", "rows": 2, "example": "SITE Canal"},
                {"prefix": "ZONE", "rows": 2, "example": "ZONE East"}])

    def test_published_page_table_retains_heading_and_total_as_citable_evidence(self):
        raw = b"pdf_page,table_locator,table_row,table_column,printed_value\n12,Table A,1,1,Units\n12,Table A,2,1,500\n"
        terms = b"fixture licence"
        source, receipt = make_source(raw, terms)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(source, "published-cells.csv", raw, receipt, terms, path)
            k = Knowledge(path, releases=[manifest])
            self.assertIn("read_page", k.operations(manifest))
            ledger = Evidence(k, False)
            first, = k.page_tables(source["id"], 12, ledger)
            self.assertTrue(ledger.allowed(first))
            self.assertEqual(first["locator"], "Table A")
            self.assertEqual([row["Column 1"] for row in first["data"]["rows"]], ["Units", "500"])
            self.assertFalse(first["data"]["truncated"])

    def test_sparse_workbook_preserves_published_formula_cache_and_missing_values(self):
        stored = io.BytesIO()
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(["Code", "Reported value", "Uncalculated"])
        sheet.append(["001", "=SUM(1,2)", "=A2"])
        sheet["Z1048576"] = "Source note"
        workbook.save(stored)
        buffer = io.BytesIO()
        with zipfile.ZipFile(stored) as original, zipfile.ZipFile(buffer, "w") as archive:
            for name in original.namelist():
                raw = original.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    raw = raw.replace(b"<f>SUM(1,2)</f><v></v>", b"<f>SUM(1,2)</f><v>3</v>")
                archive.writestr(name, raw)
        raw, terms = buffer.getvalue(), b"fixture rights"
        source, receipt = make_source(raw, terms)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(source, "sparse.xlsx", raw, receipt, terms, path)
            k = Knowledge(path, releases=[manifest])
            coverage = k.inspect(source["id"])["coverage"]
            self.assertEqual(coverage["status"], "partial")
            data, formulas, metadata = coverage["tables"]
            self.assertEqual(data["verification"]["occupied_cells"], 7)
            self.assertEqual(data["verification"]["missing_or_error_cache_cells"], 1)
            rows = k.query_component(source["id"], data["name"],
                                     f'SELECT id,code,reported_value,uncalculated,field_26 FROM "{data["name"]}" ORDER BY id',
                                     Evidence(k, False))["data"]["rows"]
            self.assertEqual(rows, [{"id":"1048576", "code":None, "reported_value":None, "uncalculated":None, "field_26":"Source note"},
                                    {"id":"2", "code":"001", "reported_value":3, "uncalculated":None, "field_26":None}])
            self.assertEqual(formulas["row_count"], 2)
            self.assertEqual(metadata["verification"]["original_formula_caches"], {"present": 1, "missing": 1, "error": 0})
            with zipfile.ZipFile(io.BytesIO(raw)) as original:
                gaps = list(unresolved_formulas(original))
            self.assertEqual(gaps, [("xl/worksheets/sheet1.xml:C2",
                                     ["Sheet", "C2", "missing", None, "A2", "xl/worksheets/sheet1.xml"])])

    def test_scanned_line_requires_matching_coordinates_text_and_confidence(self):
        box = [(1, 1), (12, 1), (12, 8), (1, 8)]
        words = [(5, 6, "01234", 96), (15, 6, "215", 100)]
        self.assertEqual(corroborate(box, "01234", .98, words), ((1, 1, 12, 8), "01234"))
        self.assertIsNone(corroborate(box, "01235", .98, words))
        self.assertIsNone(corroborate(box, "01234", .75, words))

    @unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("fitz", "pdfplumber", "pypdfium2"))
                         and shutil.which("pdftotext"), "offline PDF geometry tools required")
    def test_one_row_comparison_retains_numeric_identifier_in_the_correct_cell(self):
        import fitz
        from scripts.pdf_spatial_tables import extract

        with fitz.open() as pdf:
            page = pdf.new_page()
            page.draw_rect((40, 50, 340, 90))
            page.draw_line((220, 50), (220, 90))
            page.insert_text((50, 70), "Facility identifier")
            page.insert_text((235, 70), "00120")
            rows, report = extract(pdf.tobytes(), [1])
        self.assertEqual([(v[2], v[3], v[-1]) for _, v in rows], [(1, 1, "Facility identifier"), (1, 2, "00120")])
        self.assertEqual(report[1]["held"], 0)

    @unittest.skipUnless(importlib.util.find_spec("fitz") and shutil.which("pdftotext"), "offline PDF tools required")
    def test_pdf_reconciled_records_respect_data_only_rights_and_line_wrap(self):
        import fitz
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((55, 55), "Declared measurement")
            page.insert_text((55, 85), "Split label")
            page.insert_text((245, 100), "13")
            page.insert_text((315, 100), "9.5")
            page.insert_text((55, 130), "Complete row")
            page.insert_text((245, 130), "26")
            page.insert_text((315, 130), "-")
            continued = pdf.new_page()
            for label, y in (("Continued A", 70), ("Continued B", 90)):
                continued.insert_text((55, y), label)
                continued.insert_text((245, y), "30")
                continued.insert_text((315, y), "7.5")
            pdf.new_page()  # The layout is no longer anchored after a break.
            unanchored = pdf.new_page()
            for label, y in (("Unreviewed A", 70), ("Unreviewed B", 90)):
                unanchored.insert_text((55, y), label)
                unanchored.insert_text((245, y), "91")
                unanchored.insert_text((315, y), "8.5")
            raw = pdf.tobytes()
        terms = b"fixture data licence"
        source, receipt = make_source(raw, terms)
        profile = {"title":"Reviewed records", "page_header_patterns":["Declared measurement"],
                   "expected_pages":1, "expected_rows":2,
                   "fields":[{"name":"Unit","type":"text"}, {"name":"Count","type":"integer"},
                             {"name":"Rate","type":"decimal","null_markers":["-"]}]}
        receipt.update(scope="data_only", reviewed_layout=profile)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(source, "records.pdf", raw, receipt, terms, path)
            k = Knowledge(path, releases=[manifest])
            coverage = k.inspect(source["id"])["coverage"]
            self.assertFalse(coverage["original"]["downloadable"])
            self.assertFalse((path / "originals").exists())
            self.assertEqual(coverage["status"], "partial")
            table, = coverage["tables"]
            self.assertEqual(table["verification"]["verified_rows"], 4)
            self.assertEqual(table["verification"]["physical_pages_checked"], 4)
            self.assertEqual(table["verification"]["held_rows"], 2)
            rows = k.query_component(source["id"], table["name"],
                                     f'SELECT unit,count,rate FROM "{table["name"]}" ORDER BY pdf_page, source_line',
                                     Evidence(k, False))["data"]["rows"]
            self.assertEqual(rows, [{"unit":"Split label", "count":13, "rate":9.5},
                                    {"unit":"Complete row", "count":26, "rate":None},
                                    {"unit":"Continued A", "count":30, "rate":7.5},
                                    {"unit":"Continued B", "count":30, "rate":7.5}])

    def test_multi_sheet_tables_and_original_are_bound_to_the_same_edition(self):
        buffer = io.BytesIO()
        workbook = openpyxl.Workbook()
        workbook.active.title = "Summary"
        workbook.active.append(["Name", "Code", "Count"])
        workbook.active.append(["north", "001", 7])
        detail = workbook.create_sheet("Annex")
        detail.append(["Code", "Count", "Count"])
        detail.append(["001", 3, 4])
        detail.append([None, 5, 6])
        detail.auto_filter.ref = "A1:C3"
        wide = workbook.create_sheet("Wide")
        wide.append([f"Field {n}" for n in range(1, 41)])
        wide.append(list(range(1, 41)))
        workbook.save(buffer)
        raw, terms = buffer.getvalue(), b"test-licence"
        source, receipt = make_source(raw, terms)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(source, "matrix.xlsx", raw, receipt, terms, path)
            self.assertEqual(build_edition(manifest, "matrix.xlsx", raw, receipt, terms, path), manifest)
            knowledge = Knowledge(path, releases=[manifest])
            ledger = Evidence(knowledge, False)
            coverage = knowledge.inspect(source["id"])["coverage"]
            self.assertEqual(coverage["status"], "complete")
            self.assertEqual(sum(table["row_count"] for table in coverage["tables"][:3]), 4)
            self.assertEqual(coverage["table_count"], 4)
            table = coverage["tables"][1]
            result = knowledge.query_component(source["id"], table["name"],
                f'SELECT id, code, count_3 FROM "{table["name"]}" ORDER BY id', ledger)
            self.assertEqual(result["data"]["rows"], [{"id": "2", "code": "001", "count_3": 4},
                                                       {"id": "3", "code": None, "count_3": 6}])
            self.assertEqual(result["data"]["input_releases"][0]["component_checksum"], table["sha256"])
            self.assertEqual([x["locator"] for x in result["data"]["input_records"]],
                             ["matrix.xlsx / Annex / row 2", "matrix.xlsx / Annex / row 3"])
            wide_name = coverage["tables"][2]["name"]
            last_field = knowledge.query_component(source["id"], wide_name,
                                                    f'SELECT field_40 FROM "{wide_name}"', ledger)
            self.assertEqual(last_field["data"]["rows"], [{"field_40": 40}])
            metadata = coverage["tables"][3]
            filtered = knowledge.query_component(source["id"], metadata["name"],
                f'SELECT attributes_json FROM "{metadata["name"]}" WHERE qualified_tag LIKE "%}}autoFilter"', ledger)
            self.assertEqual([json.loads(row["attributes_json"]) for row in filtered["data"]["rows"]], [{"ref": "A1:C3"}])
            self.assertEqual((path / "originals" / source["upstream_checksum"]).read_bytes(), raw)
            with self.assertRaisesRegex(ValueError, "terms receipt"):
                build_edition(source, "matrix.xlsx", raw, {**receipt, "scope":"selected_excerpt"}, terms, path)
            with self.assertRaisesRegex(ValueError, "original size"):
                (path / "originals" / source["upstream_checksum"]).write_bytes(b"broken")
                Knowledge(path, releases=[manifest])

    def test_partial_archive_and_metadata_only_are_distinct(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("records.csv", "code;value\n001;10\n002;20\n")
            archive.writestr("notes.rtf", "{example}")
        raw, terms = buffer.getvalue(), b"test-licence"
        src, rights = make_source(raw, terms)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = build_edition(src, "archive.zip", raw, rights, terms, path)
            metadata = {**src, "id": "annex-entry", "type": "metadata"}
            k = Knowledge(path, releases=[manifest, metadata])
            page = k.source_page()["sources"]
            self.assertEqual([row["coverage"]["status"] for row in page], ["metadata_only", "partial"])
            self.assertEqual(k.inspect(src["id"])["coverage"]["attachments"][1]["status"], "original_only")
            with self.assertRaises(KnowledgeError):
                k.query(["annex-entry"], "SELECT 1", Evidence(k, False))
