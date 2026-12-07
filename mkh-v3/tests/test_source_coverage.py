import hashlib
import io
from pathlib import Path
import tempfile
import unittest
import zipfile

import openpyxl

from knowledge import Evidence, Knowledge, KnowledgeError
from scripts.build_edition import build_edition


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
            self.assertEqual(coverage["rows"], 4)
            self.assertEqual(coverage["table_count"], 3)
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
