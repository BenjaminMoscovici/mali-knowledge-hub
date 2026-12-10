"""Find repeated, independently readable data columns in unruled PDF tables."""

import math
import re
from statistics import median

from scripts.pdf_grid import reference_pages, same_text

NUMBER = re.compile(r"[−+-]?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d+)?\s*%?\Z")


def page_rows(page, *, identifiers=False):
    words = sorted(page.get_text("words"), key=lambda word: (word[1], word[0]))
    lines = []
    for word in words:
        if not lines or word[1] - lines[-1][0][1] > 2.4:
            lines.append([word])
        else:
            lines[-1].append(word)
    for line in lines:
        cells = []
        gap = max(10, median(word[3] - word[1] for word in line) * .85)
        for word in sorted(line, key=lambda word: word[0]):
            if not cells or word[0] - cells[-1][-1][2] > gap:
                cells.append([word])
            else:
                cells[-1].append(word)
        values = [" ".join(word[4] for word in cell) for cell in cells]
        row, x = [], []
        for cell, value in zip(cells, values, strict=True):
            left = min(word[0] for word in cell)
            top = min(word[1] for word in cell)
            right = max(word[2] for word in cell)
            bottom = max(word[3] for word in cell)
            row.append((value, (left, top, right, bottom)))
            if NUMBER.fullmatch(value):
                x.append(right)
        # Repeated measurement columns, with a text label in column one.
        labelled = not NUMBER.fullmatch(values[0]) and any(c.isalpha() for c in values[0])
        key_value = identifiers and len(row) == 2 and bool(re.fullmatch(r"\d{5,18}", values[-1]))
        if labelled and ((len(row) >= 3 and len(x) >= 2) or key_value):
            yield line[0][1], x, row


def groups(rows):
    group = []
    for y, positions, row in rows:
        aligned = (not group or (y - group[-1][0] <= 42 and len(positions) == len(group[-1][1]) and
                   all(math.isclose(a, b, abs_tol=4, rel_tol=0) for a, b in zip(positions, group[-1][1]))))
        if not aligned:
            if len(group) >= 4:
                yield group
            group = []
        group.append((y, positions, row))
    if len(group) >= 4:
        yield group


def extract(raw, existing_pages):
    import fitz

    reference = reference_pages(raw)
    tables, gaps = [], []
    with fitz.open(stream=raw, filetype="pdf") as doc:
        if len(doc) != len(reference):
            raise ValueError("PDF readers disagree on the physical page count")
        for page, (width, height, words) in zip(doc, reference, strict=True):
            number = page.number + 1
            if (number in existing_pages or not words or page.get_image_info()
                    or abs(width - page.rect.width) > 2 or abs(height - page.rect.height) > 2):
                continue
            for index, group in enumerate(groups(page_rows(page)), 1):
                verified = []
                for i, (_, _, row) in enumerate(group, 1):
                    for j, (value, (left, top, right, bottom)) in enumerate(row, 1):
                        independent = [word for x, y, word in words
                                       if left - .75 <= x <= right + .75 and top - 1 <= y <= bottom + 1]
                        if len(value) <= 180 and independent and same_text(value, independent):
                            verified.append((f"PDF p. {number} / aligned group {index} / cell {i}:{j}",
                                             [number, i, j, value]))
                attempted = sum(len(row) for _, _, row in group)
                if len(verified) != attempted:
                    gaps.append(f"PDF p. {number} aligned group {index}: {attempted-len(verified)} cells disagreed across readers, so the group was held.")
                    continue
                tables.append((f"PDF p. {number} aligned group {index}", verified, 0))
    return tables, gaps
