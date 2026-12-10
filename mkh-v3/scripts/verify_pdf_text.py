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


def verify(raw, archive):
    import fitz

    with gzip.open(archive, "rt") as file:
        published = json.load(file)["passages"]
    pages = defaultdict(list)
    for section in published:
        pages[section["page"]].append(section["text"])
    reference = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"],
                               input=raw, capture_output=True, check=True, timeout=60).stdout.decode("utf-8").split("\f")
    if reference and reference[-1] == "":
        reference.pop()
    findings = defaultdict(list)
    with fitz.open(stream=raw, filetype="pdf") as original:
        total = len(original)
        if total != len(reference) or any(type(p) is not int or not 1 <= p <= total for p in pages):
            raise ValueError("Physical PDF page counts or indexed page keys disagree")
        for number, (page, baseline) in enumerate(zip(original, reference, strict=True), 1):
            text = "\n".join(pages[number])
            if not tokens(text) == tokens(baseline):
                findings["text disagreement"].append(number)
            if page.get_image_info():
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
            "embedded_files": attachments, "page_findings": dict(findings)}


def certify(source, findings, reviewed_layout):
    from knowledge import json_text
    from scripts.build_edition import checksum, packaged_release

    edition = source["edition_snapshot"]
    if (edition["rights"]["scope"] != "whole_work" or edition["tables"] or edition.get("attachments")
            or any(not gap.startswith(("Automatic PDF text and table extraction does not establish complete",
                                       "PDF table detection reached its processing limit after page ")) for gap in edition["gaps"])
            or findings["page_findings"] or findings["embedded_files"]
            or findings["physical_pages"] != source["document_snapshot"]["pages"]
            or reviewed_layout != "Each original page reviewed for material tables and graphics"):
        raise ValueError("A document cannot be certified while content or review remains unresolved")
    verified = {
        "method": "Per-page word reconciliation against Poppler, PDF object inventory and visual layout review",
        "physical_pages": findings["physical_pages"], "indexed_pages": findings["indexed_pages"],
    }
    result = {**source, "edition_snapshot": {**edition, "gaps": [], "document_verification": verified}}
    result["release"] = packaged_release(result)
    result["compatible_releases"] = list(dict.fromkeys([*source.get("compatible_releases", []), source["release"]]))
    result["compatible_fingerprints"] = list(dict.fromkeys([*source.get("compatible_fingerprints", []),
                                                            checksum(json_text(source).encode())]))
    return result
