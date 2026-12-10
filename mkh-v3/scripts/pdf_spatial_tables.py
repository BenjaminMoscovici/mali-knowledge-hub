"""Recover ruled cells with a new grid detector and independently positioned words."""

from collections import Counter
import io

from scripts.pdf_grid import reference_pages, same_text
from scripts.verify_pdf_text import matches_ordered_glyphs


def reconcile(value, words):
    # Keep space-sensitive numeric tokens even when readers disagree on ligatures or text wrapping.
    if not value or not words:
        return False
    return matches_ordered_glyphs(value, " ".join(words)) or same_text(value, words)


def extract(raw, page_numbers):
    import fitz
    import pdfplumber
    import pypdfium2 as pdfium

    reference = reference_pages(raw)
    result, report = [], {}
    settings = {"vertical_strategy": "lines", "horizontal_strategy": "lines", "snap_tolerance": 2,
                "join_tolerance": 3, "intersection_tolerance": 4, "edge_min_length": 5}
    with (pdfplumber.open(io.BytesIO(raw)) as original, pdfium.PdfDocument(raw) as alternate,
          fitz.open(stream=raw, filetype="pdf") as native):
        if len(original.pages) != len(reference) or len(alternate) != len(reference) or len(native) != len(reference):
            raise ValueError("PDF engines disagree on physical page count")
        for number in sorted(set(page_numbers)):
            page = original.pages[number - 1]
            width, height, words = reference[number - 1]
            count = Counter({"grids": 0, "verified": 0, "held": 0, "blank": 0})
            held_cells = []
            if abs(width - page.width) > 2 or abs(height - page.height) > 2:
                count["alignment_failure"] += 1
                report[number] = dict(count)
                continue
            other_page = alternate[number - 1]
            other_text = other_page.get_textpage()
            try:
                candidates = page.find_tables(settings)
                for index, table in enumerate(candidates, 1):
                    matrix = table.extract(x_tolerance=1.5, y_tolerance=2)
                    cells = []
                    for row_index, (row, boxes) in enumerate(zip(matrix, table.rows, strict=True), 1):
                        for col_index, (value, box) in enumerate(zip(row, boxes.cells, strict=True), 1):
                            if box is None:
                                continue
                            left, top, right, bottom = box
                            text = (value or "").strip()
                            relevant = [w for x, y, w in words if left <= x < right and top <= y < bottom]
                            state = ("blank" if not text and not relevant else
                                     "verified" if reconcile(text, relevant) else "held")
                            if state == "held" and text and other_page.get_rotation() == 0:
                                other_width, other_height = other_page.get_size()
                                if abs(other_width - width) < 1 and abs(other_height - height) < 1:
                                    alternate_text = other_text.get_text_bounded(left, other_height - bottom,
                                                                                 right, other_height - top).strip()
                                    if alternate_text and matches_ordered_glyphs(text, alternate_text):
                                        state = "verified"
                                        count["verified_by_pdfium"] += 1
                                    elif alternate_text:
                                        native_text = native[number - 1].get_textbox(fitz.Rect(box)).strip()
                                        if matches_ordered_glyphs(native_text, alternate_text):
                                            state, text = "verified", alternate_text
                                            count["verified_by_two_page_readers"] += 1
                            cells.append((state, row_index, col_index, box, text))
                    if max((len(row) for row in matrix), default=0) < 2:
                        continue
                    minimum = 2 if len(matrix) == 1 else 4
                    if sum(state == "verified" for state, *_ in cells) < minimum:
                        if any(state == "held" for state, *_ in cells):
                            count["unusable_grids"] += 1
                        continue
                    count["grids"] += 1
                    for state, row, column, box, text in cells:
                        count[state] += 1
                        if state == "held":
                            held_cells.append({"grid": index, "row": row, "column": column,
                                               "bounds": [round(x, 2) for x in box]})
                            continue
                        label = f"PDF p. {number} / grid {index} / cell {row}:{column}"
                        result.append((label, [number, index, row, column, *[round(v, 2) for v in box], state, text or None]))
                report[number] = {**count, "held_cells": held_cells}
            finally:
                other_text.close()
                other_page.close()
                page.close()
    return result, report
