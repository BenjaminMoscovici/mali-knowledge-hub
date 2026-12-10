"""Verify scanned table rows against the rendered page, within an explicit OCR budget."""

from collections import Counter
import csv
import io
import os
import subprocess
import time
import unicodedata

from scripts.pdf_aligned_rows import groups, page_rows
from scripts.pdf_grid import reference_pages, same_text


def ocr_group(page, group, language):
    import fitz

    cells = [box for _, _, row in group for _,box in row]
    left = max(0, min(b[0] for b in cells) - 5)
    top = max(0, min(b[1] for b in cells) - 4)
    right = min(page.rect.width, max(b[2] for b in cells) + 5)
    bottom = min(page.rect.height, max(b[3] for b in cells) + 4)
    zoom = 3.2
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=fitz.Rect(left,top,right,bottom), colorspace=fitz.csGRAY)
    result = subprocess.run(["tesseract", "stdin", "stdout", "-l", language, "--psm", "6",
                             "-c", "tessedit_create_tsv=1"],
                            input=pix.tobytes("png"), capture_output=True, check=True, timeout=16,
                            env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    out = []
    reader = csv.DictReader(io.StringIO(result.stdout.decode()), delimiter="\t", quoting=csv.QUOTE_NONE)
    if not {"text", "left", "top", "width", "height", "conf"}.issubset(reader.fieldnames or []):
        raise ValueError("Tesseract returned no TSV word geometry")
    for row in reader:
        if (row.get("text") or "").strip():
            x = (int(row["left"]) + int(row["width"]) / 2 + pix.x) / zoom
            y = (int(row["top"]) + int(row["height"]) / 2 + pix.y) / zoom
            out.append((x, y, row["text"], float(row["conf"])))
    return out


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def compare_row(row, reference, optical):
    for value, (left, top, right, bottom) in row:
        candidates = [w for x,y,w in reference if left-1 <= x <= right+1 and top-1 <= y <= bottom+1]
        if len(value) > 180 or not candidates or not same_text(value, candidates):
            return False
        printed = [(x,y,w,confidence) for x,y,w,confidence in optical
                   if left-2 <= x <= right+2 and top-2 <= y <= bottom+2]
        if not printed or any(confidence < 72 for _,_,_,confidence in printed):
            return False
        text = " ".join(w for _,_,w,_ in sorted(printed))
        if normalized(value) != normalized(text):
            return False
    return True


def extract(raw, *, language, page_limit=25, seconds=100, exclude_pages=()):
    import fitz

    start = time.monotonic()
    report = Counter()
    pages_checked, tables, gaps = [], [], []
    reference = reference_pages(raw)
    with fitz.open(stream=raw, filetype="pdf") as doc:
        if len(doc) != len(reference):
            raise ValueError("PDF readers disagree on the physical page count")
        for page, (width, height, words) in zip(doc, reference, strict=True):
            if page.number + 1 in exclude_pages or not page.get_image_info():
                continue
            report["scanned_pages"] += 1
            if not words or abs(width - page.rect.width) > 2 or abs(height - page.rect.height) > 2:
                report["without_usable_positioned_text"] += 1
                continue
            candidates = list(groups(page_rows(page, identifiers=True)))
            if not candidates:
                continue
            report["candidate_pages"] += 1
            if len(pages_checked) >= page_limit or time.monotonic()-start >= seconds:
                continue
            number = page.number + 1
            pages_checked.append(number)
            for index, group in enumerate(candidates, 1):
                if time.monotonic()-start >= seconds:
                    report["groups_not_ocr_checked"] += 1
                    continue
                try:
                    optical = ocr_group(page,group,language)
                except (subprocess.SubprocessError, ValueError):
                    report["ocr_errors"] += 1
                    continue
                rows = [(i, row) for i,(_,_,row) in enumerate(group,1) if compare_row(row,words,optical)]
                report["unresolved_rows"] += len(group) - len(rows)
                if len(rows) < 2:
                    report["confirmed_rows_held_as_isolated"] += len(rows)
                    continue
                label = f"PDF p. {number} optical group {index}"
                values = [(f"{label} / cell {i}:{j}", [number,i,j,value])
                          for i,row in rows for j,(value,_) in enumerate(row,1)]
                report["exposed_rows"] += len(rows)
                tables.append((label,values,0))
    report["optical_pages_checked"] = len(pages_checked)
    report["candidate_pages_not_ocr_checked"] = report["candidate_pages"] - len(pages_checked)
    report["pages"] = pages_checked
    gaps.append("Scanned groups expose only rows that agree with the rendered page and both embedded-text readers.")
    if report["unresolved_rows"] or report["candidate_pages_not_ocr_checked"] or report["ocr_errors"]:
        gaps.append(f"Optical table audit held {report['unresolved_rows']} candidate rows and left "
                    f"{report['candidate_pages_not_ocr_checked']} candidate pages outside the OCR budget.")
    return tables, gaps, dict(report)
