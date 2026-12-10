"""Audit each physical page of a text-first PDF against the published passages."""

from collections import Counter, defaultdict
import gzip
import json
import re
import subprocess
import unicodedata


def tokens(text):
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "")
    return Counter(re.findall(r"[^\s]+", text))


def glyphs(text):
    return "".join(unicodedata.normalize("NFKC", text).replace("\u00ad", "").split())


def pdf_text(raw, layout):
    data = subprocess.run(["pdftotext", layout, "-enc", "UTF-8", "-", "-"], input=raw,
                          capture_output=True, check=True, timeout=60).stdout.decode("utf-8").split("\f")
    if data and not data[-1]:
        data.pop()
    return data


def matches_ordered_glyphs(published, reference):
    # Raw PDF order distinguishes missing/reordered contents from reader word boundaries.
    # Preserve numeric token boundaries even when the visual text readers split words differently.
    number = r"\d+(?:[.,]\d+)*"
    return glyphs(published) == glyphs(reference) and re.findall(number, published) == re.findall(number, reference)


def verify(raw, archive):
    import fitz

    with gzip.open(archive, "rt") as file:
        published = json.load(file)["passages"]
    pages = defaultdict(list)
    for section in published:
        pages[section["page"]].append(section["text"])
    reference = pdf_text(raw, "-layout")
    findings = defaultdict(list)
    reconciled = []
    raw_order = None
    with fitz.open(stream=raw, filetype="pdf") as original:
        total = len(original)
        if total != len(reference) or any(type(p) is not int or not 1 <= p <= total for p in pages):
            raise ValueError("Physical PDF page counts or indexed page keys disagree")
        for number, (page, baseline) in enumerate(zip(original, reference, strict=True), 1):
            text = "\n".join(pages[number])
            scanned = bool(page.get_image_info())
            if tokens(text) != tokens(baseline):
                if not scanned and raw_order is None:
                    raw_order = pdf_text(raw, "-raw")
                if not scanned and len(raw_order) == total and matches_ordered_glyphs(text, raw_order[number - 1]):
                    reconciled.append(number)
                else:
                    findings["text disagreement"].append(number)
            if scanned:
                findings["raster or scanned content"].append(number)
            # Substantive graphics, vertical grid lines and non-flat shapes need separate verification.
            if any(path["rect"].height > 2.6 or
                   any(item[0] not in {"l", "re"} for item in path["items"]) for path in page.get_drawings()):
                findings["vector graphics or ruled layout"].append(number)
            if next(page.widgets() or iter(()), None) is not None:
                findings["interactive form"].append(number)
            if next(page.annots() or iter(()), None) is not None:
                findings["annotations"].append(number)
        attachments = original.embfile_count()
    return {"physical_pages": total, "indexed_pages": sum(bool(t) for t in pages.values()),
            "embedded_files": attachments, "page_findings": dict(findings), "ordered_glyph_reconciliations": reconciled}


def certify(source, findings, reviewed_layout, *, decorative_pages=(), text_markups=None, grid_review=None):
    from knowledge import json_text
    from scripts.build_edition import checksum, packaged_release

    edition = source["edition_snapshot"]
    pending = dict(findings["page_findings"])
    markups = text_markups or []
    grid_review = grid_review or {}
    reviewed_pages = set(decorative_pages) | set(grid_review)
    if reviewed_pages == set(pending.get("vector graphics or ruled layout", [])):
        pending.pop("vector graphics or ruled layout", None)
    if markups and {item["page"] for item in markups} == set(pending.get("annotations", [])):
        pending.pop("annotations")
    table_proof = [table["verification"] for table in edition["tables"]
                   if table.get("verification", {}).get("complete_grid_review")]
    markup_proof = sum(table["row_count"] for table in edition["tables"]
                       if table.get("verification", {}).get("annotation_inventory"))
    verified_grids = (bool(grid_review) and len(table_proof) == 1 and
                      table_proof[0]["reviewed_grid_pages"] == sorted(grid_review) and
                      all(r.get("grids") and not any(r.get(flag) for flag in ("held", "alignment_failure", "unusable_grids"))
                          for r in grid_review.values()))
    permitted_components = (verified_grids if grid_review else
                            sum(table["row_count"] for table in edition["tables"]) == markup_proof)

    def accounted_for(gap):
        return (gap.startswith(("Automatic PDF text and table extraction does not establish complete",
                                "PDF table detection reached its processing limit after page ")) or
                (verified_grids and (gap.startswith("Only reconciled cells from detected grids") or
                 re.fullmatch(r"\d+ (?:candidate cells were held because both PDF engines did not agree\.|"
                              r"additional page or table gaps are listed in the coverage inventory\.)", gap))))

    def resolved_placeholder(attachment):
        if attachment["status"] != "unverified":
            return False
        name = attachment["name"]
        if re.fullmatch(r"PDF grid detection stopped at page \d+ of \d+\.", name):
            return True
        match = re.fullmatch(r"PDF p\. (\d+) table \d+ was held because too few eligible cells could be verified\.", name)
        return bool(match and int(match.group(1)) in grid_review)

    if (edition["rights"]["scope"] != "whole_work" or not permitted_components
            or any(not resolved_placeholder(a) for a in edition.get("attachments", []))
            or markup_proof != len(markups)
            or any(not accounted_for(gap) for gap in edition["gaps"])
            or pending or findings["embedded_files"]
            or findings["physical_pages"] != source["document_snapshot"]["pages"]
            or reviewed_layout != "Each original page reviewed for material tables and graphics"):
        raise ValueError("A document cannot be certified while content or review remains unresolved")
    verified = {
        "method": "Per-page words and ordered glyphs reconciled against Poppler, with PDF object inventory and visual layout review",
        "physical_pages": findings["physical_pages"], "indexed_pages": findings["indexed_pages"],
        "ordered_glyph_reconciliations": findings.get("ordered_glyph_reconciliations", []),
        "decorative_layout_pages": sorted(decorative_pages),
        "verified_text_markups": len(markups),
        "verified_grid_pages": sorted(grid_review),
    }
    result = {**source, "edition_snapshot": {**edition, "gaps": [], "attachments": [], "document_verification": verified}}
    result["release"] = packaged_release(result)
    result["compatible_releases"] = list(dict.fromkeys([*source.get("compatible_releases", []), source["release"]]))
    result["compatible_fingerprints"] = list(dict.fromkeys([*source.get("compatible_fingerprints", []),
                                                            checksum(json_text(source).encode())]))
    return result
