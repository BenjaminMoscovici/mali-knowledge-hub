"""Stage independently verified PDF components without changing the existing reuse grant."""

from contextlib import closing
import re
import sqlite3

from disk_tables import open_snapshot
from knowledge import json_text
from scripts.build_edition import Package, checksum, packaged_release
from scripts import pdf_grid, pdf_optical_tables


def covered_pages(bundle, canon):
    pages = set()
    for table in bundle["tables"]:
        if match := re.match(r"PDF p\. (\d+) table \d+", table["title"]):
            pages.add(int(match[1]))
        if "pdf_page" not in table["columns"]:
            continue
        path = canon / "edition-tables" / (table["sha256"] + ".sqlite.gz")
        with closing(sqlite3.connect(open_snapshot(path, table["sha256"]), uri=True)) as db:
            pages.update(row[0] for row in db.execute(f'SELECT DISTINCT pdf_page FROM "{table["name"]}"'))
    return pages


def recover(source, raw, canon, *, optical=True, ruled=True, optical_pages=25, optical_seconds=100):
    edition = source["edition_snapshot"]
    rights = edition["rights"]
    if (checksum(raw) != source["upstream_checksum"] or rights["upstream_sha256"] != source["upstream_checksum"]
            or not edition["gaps"] or rights["scope"] not in {"whole_work", "data_only"}):
        raise ValueError("Recovery requires the exact original of an incomplete approved PDF")
    covered = covered_pages(edition, canon)
    package = Package(canon)
    reports = {}
    if ruled:
        tables, gaps = pdf_grid.extract(raw, seconds=70, include_text=rights["scope"] == "whole_work",
                                        require_tables=False, exclude_pages=covered, digital_grids_only=True)
        if rights["scope"] == "data_only":
            tables = list(pdf_grid.factual_cells(tables))
        reports["ruled"] = {"new_groups": len(tables), "attempt_gaps": gaps, "excluded_published_pages": len(covered)}
        if tables:
            package.store_verified_grids(tables, gaps, title="Additional corroborated ruled PDF table cells")
    if optical:
        tables, gaps, report = pdf_optical_tables.extract(
            raw, language=rights.get("ocr_language", "fra+eng"), exclude_pages=covered,
            page_limit=optical_pages, seconds=optical_seconds)
        reports["optical"] = report
        if rights["scope"] == "data_only":
            tables = list(pdf_grid.factual_cells(tables))
        if tables:
            package.store_verified_grids(tables, [], title="Optically corroborated scanned PDF table cells")
            package.tables[-1]["verification"].update(
                method="Each published cell reconciled to two positioned PDF readers and rendered-page OCR",
                optical_audit=report)
            package.gaps.extend(gaps)
    if not package.tables:
        return None, reports
    if {t["name"] for t in package.tables} & {t["name"] for t in edition["tables"]}:
        raise ValueError("A recovery component is already present in this edition")
    new_edition = {**edition, "tables": [*edition["tables"], *package.tables],
                   "gaps": list(dict.fromkeys([*edition["gaps"], *package.gaps])),
                   "attachments": [*edition["attachments"], *package.attachments]}
    upgraded = {**source,"edition_snapshot":new_edition}
    upgraded["release"] = packaged_release(upgraded)
    upgraded["compatible_releases"] = list(dict.fromkeys([*source.get("compatible_releases", []), source["release"]]))
    upgraded["compatible_fingerprints"] = list(dict.fromkeys([*source.get("compatible_fingerprints", []),
                                                               checksum(json_text(source).encode())]))
    return upgraded, reports
