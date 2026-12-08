"""Extract and reconcile recurring tabular PDF layouts with reviewed field definitions."""

from collections import Counter
import math
import re
import subprocess
import unicodedata


def compact(text):
    return "".join(unicodedata.normalize("NFKC", text).split()).replace("−", "-")


def coordinate_lines(page):
    """Use a separate PDF engine and physical baselines to verify source rows."""
    lines = []
    baseline = None
    for word in sorted(page.get_text("words"), key=lambda w: (w[1], w[0])):
        if baseline is None or word[1] - baseline > 1.5:
            lines.append([])
            baseline = word[1]
        lines[-1].append(word)
    return Counter(compact(" ".join(w[4] for w in sorted(line, key=lambda w: w[0]))) for line in lines)


def field_value(value, field):
    kind = field["type"]
    if kind == "text":
        return value
    if kind == "choice":
        if value not in field["values"]:
            raise ValueError("A value is outside the reviewed categories")
        return value
    if kind not in {"integer", "decimal"}:
        raise ValueError("Unknown reviewed field type")
    if value in field.get("null_markers", []):
        return None
    number = compact(value)
    if kind == "integer":
        if not re.fullmatch(r"-?\d+", number):
            raise ValueError("Invalid source integer")
        return int(number)
    number = number.strip("%").replace(field.get("decimal_separator", "."), ".")
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", number):
        raise ValueError("Invalid source decimal")
    number = float(number)
    if not math.isfinite(number):
        raise ValueError("Non-finite source number")
    return number


def extract(raw, profile):
    import fitz

    fields = profile["fields"]
    title = profile["title"]
    if not 2 <= len(fields) <= 64 or not title or len(title) > 120 or len({f["name"] for f in fields}) != len(fields):
        raise ValueError("Invalid layout schema")
    required = sum(not f.get("optional") for f in fields)
    if any(f.get("optional") for f in fields[:required]):
        raise ValueError("Optional values must be trailing fields")
    headers = [re.compile(item, re.I) for item in profile["page_header_patterns"]]
    if not headers:
        raise ValueError("Layout must have an independently recognizable page header")
    raw_pages = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"],
                               input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               check=True, timeout=90).stdout.decode("utf-8").split("\f")
    if raw_pages and not raw_pages[-1].strip():
        raw_pages.pop()
    result = []
    page_checks = []
    with fitz.open(stream=raw, filetype="pdf") as doc:
        if len(raw_pages) != len(doc):
            raise ValueError("PDF engines disagree on physical page count")
        continuing = False
        for number, (text, page) in enumerate(zip(raw_pages, doc, strict=True), 1):
            lines = text.splitlines()
            header_text = " ".join(lines[:20])
            header = all(pattern.search(header_text) for pattern in headers)
            verified_lines = coordinate_lines(page)
            page_rows = []
            checked = 0
            unresolved = 0
            parse_rejections = 0
            for line_number, line in enumerate(lines, 1):
                cells = re.split(r" {2,}", line.strip())
                if not required - 1 <= len(cells) <= len(fields):
                    continue
                label_line = None
                data_looks_numeric = bool(re.fullmatch(r"[+−\-\d\s.,%]+", cells[0]))
                if (data_looks_numeric and fields[0]["type"] == "text" and line_number > 1
                        and len(cells) < len(fields)):
                    preceding = lines[line_number - 2]
                    preceding_text = preceding.strip()
                    if (preceding_text and not re.search(r" {2,}", preceding_text)
                            and len(line) - len(line.lstrip()) > len(preceding) - len(preceding.lstrip()) + 4):
                        cells.insert(0, preceding_text)
                        label_line = preceding
                if not required <= len(cells) <= len(fields):
                    continue
                try:
                    parsed = [field_value(value, field) for value, field in zip(cells, fields)]
                except ValueError:
                    if sum(bool(re.fullmatch(r"[+−\-\d\s.,%]+", field)) for field in cells) >= required - 1:
                        parse_rejections += 1
                    continue
                combined = compact((label_line or "") + line)
                keys = [combined] if verified_lines[combined] > 0 else (
                    [compact(label_line), compact(line)] if label_line is not None else [combined])
                if any(verified_lines[key] < count for key, count in Counter(keys).items()):
                    unresolved += 1
                    continue
                verified_lines.subtract(keys)
                checked += 1
                values = parsed + [None] * (len(fields) - len(parsed))
                indent = label_line if label_line is not None else line
                page_rows.append((f"PDF p. {number} / line {line_number}",
                                  [number, line_number, len(indent) - len(indent.lstrip()), *values]))
            # Each continuation must follow an admitted page and independently reproduce its row layout.
            # Disconnected candidates are visible in the receipt but require a new header or review.
            if header or (continuing and checked >= 2 and checked >= unresolved + parse_rejections):
                status = "header" if header else "continuation"
                result.extend(page_rows)
            else:
                status = "held" if checked or unresolved or parse_rejections else "no_matching_rows"
            continuing = status in {"header", "continuation"}
            page_checks.append({"page": number, "status": status, "verified_rows": checked if continuing else 0,
                                "held_rows": checked if not continuing else 0,
                                "engine_disagreements": unresolved, "parse_rejections": parse_rejections})
    if not result:
        raise ValueError("The reviewed PDF layout produced no independently verified rows")
    return result, page_checks
