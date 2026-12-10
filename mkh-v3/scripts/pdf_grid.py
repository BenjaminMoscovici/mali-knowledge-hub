"""Reconcile positioned table cells against an independent PDF word stream."""

from collections import Counter
import re
import signal
import subprocess

from scripts.pdf_records import compact

NUMERIC = re.compile(r"^[+−\-]?\s*(?:\d[\d\s.,]*%?|[-−–—])$")


def reference_pages(raw):
    from lxml import html
    output = subprocess.run(["pdftotext", "-bbox", "-enc", "UTF-8", "-", "-"], input=raw,
                            capture_output=True, check=True, timeout=90).stdout
    root = html.fromstring(output)
    result = []
    for page in root.findall(".//{*}page"):
        words = []
        for word in page.findall(".//{*}word"):
            x = (float(word.attrib["xmin"]) + float(word.attrib["xmax"])) / 2
            y = (float(word.attrib["ymin"]) + float(word.attrib["ymax"])) / 2
            words.append((x, y, word.text or ""))
        result.append((float(page.attrib["width"]), float(page.attrib["height"]), words))
    return result


def same_text(value, words):
    # Reading order may differ for multi-line headings. Reconcile all tokens instead.
    return Counter(compact(token) for token in value.split()) == Counter(compact(word) for word in words)


def factual_cells(tables):
    """Keep observations and short field labels under permission limited to factual data."""
    for label, rows, unresolved in tables:
        eligible = []
        for locator, row in rows:
            value = " ".join(row[-1].split())
            if NUMERIC.fullmatch(value) or (len(value) <= 100 and len(value.split()) <= 12
                                            and not re.search(r"[!?;]|\.\s+[A-ZÀ-Ü]", value)):
                eligible.append((locator, row))
        if sum(bool(NUMERIC.fullmatch(" ".join(row[-1].split())) and any(c.isdigit() for c in row[-1]))
               for _, row in eligible) >= 4:
            yield label, eligible, unresolved + len(rows) - len(eligible)


def extract(raw, seconds=45, *, include_text=False, require_tables=True, exclude_pages=(), digital_grids_only=False):
    import fitz
    pages = reference_pages(raw)
    tables, gaps = [], []
    expired = False

    def timeout(signum, frame):
        nonlocal expired
        expired = True
        raise TimeoutError("PDF grid detection reached its processing limit")

    with fitz.open(stream=raw, filetype="pdf") as doc:
        if len(pages) != len(doc):
            raise ValueError("PDF engines disagree on physical page count")
        previous = signal.signal(signal.SIGALRM, timeout)
        try:
            signal.alarm(seconds)
            for page, (width, height, words) in zip(doc, pages, strict=True):
                number = page.number + 1
                if number in exclude_pages:
                    continue
                paths = None
                if digital_grids_only:
                    if page.get_image_info():
                        continue
                    paths = page.get_drawings()
                    if not any(path["rect"].height > 6 for path in paths):
                        continue
                if not words:
                    gaps.append(f"PDF page {number} has no independently verifiable positioned text.")
                    continue
                if abs(width - page.rect.width) > 2 or abs(height - page.rect.height) > 2:
                    gaps.append(f"PDF page {number} could not be aligned across PDF engines.")
                    continue
                found = page.find_tables(paths=paths)
                if expired:
                    raise TimeoutError
                if found is None:
                    gaps.append(f"PDF page {number} could not be scanned for table grids.")
                    continue
                for index, table in enumerate(found.tables, 1):
                    values = table.extract()
                    verified, unresolved, measurements = [], 0, 0
                    for row_index, (row, cells) in enumerate(zip(values, table.rows, strict=True), 1):
                        for col_index, (value, box) in enumerate(zip(row, cells.cells, strict=True), 1):
                            if not value or not box:
                                continue
                            left, top, right, bottom = box
                            represented = [w for x, y, w in words if left <= x < right and top <= y < bottom]
                            if not represented or not same_text(value, represented):
                                unresolved += 1
                                continue
                            text = value.strip()
                            if len(text) > 180:
                                unresolved += 1
                                continue
                            if "\n" not in text and NUMERIC.fullmatch(text) and any(ch.isdigit() for ch in text):
                                measurements += 1
                            verified.append((f"PDF p. {number} / table {index} / cell {row_index}:{col_index}",
                                             [number, row_index, col_index, text]))
                    text_grid = (include_text and len(verified) >= 4
                                 and len({row[1][1] for row in verified}) >= 2
                                 and len({row[1][2] for row in verified}) >= 2)
                    if measurements >= 4 or text_grid:
                        tables.append((f"PDF p. {number} table {index}", verified, unresolved))
                    elif unresolved:
                        gaps.append(f"PDF p. {number} table {index} was held because too few eligible cells could be verified.")
        except TimeoutError:
            gaps.append(f"PDF grid detection stopped at page {number} of {len(doc)}.")
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    if not tables and require_tables:
        raise ValueError("No verifiable numeric table grids were found")
    return tables, gaps
