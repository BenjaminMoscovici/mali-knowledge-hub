"""Read workbook and worksheet metadata directly from OOXML without executing formulas."""

import re
from collections import Counter
from xml.etree import ElementTree as ET


MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
HEADERS = ["Workbook part", "Node path", "Parent path", "Qualified tag", "Attributes JSON", "Text", "Tail text"]
WORKSHEET = re.compile(r"xl/worksheets/[^/]+\.xml\Z")
LINKS = re.compile(r"xl/(?:worksheets/)?_rels/[^/]+\.xml\.rels\Z")


def inventory(archive, cell_limit):
    rows = []
    cache = Counter({"missing": 0, "error": 0, "present": 0})
    for part in sorted(archive.namelist()):
        worksheet = WORKSHEET.fullmatch(part)
        if not (worksheet or LINKS.fullmatch(part) or part in {"xl/workbook.xml", "xl/styles.xml"}):
            continue
        root = ET.fromstring(archive.read(part))
        stack = [(root, "/0", None)]
        while stack:
            node, path, parent = stack.pop()
            if worksheet and node.tag == MAIN + "sheetData":
                for cell in node.iter(MAIN + "c"):
                    if cell.find(MAIN + "f") is None:
                        continue
                    if cell.get("t") == "e":
                        cache["error"] += 1
                    elif cell.findtext(MAIN + "v") in (None, ""):
                        cache["missing"] += 1
                    else:
                        cache["present"] += 1
                continue
            rows.append((part + path, [part, path, parent, node.tag, dict(node.attrib), node.text, node.tail]))
            if len(rows) * len(HEADERS) > cell_limit:
                raise ValueError("Workbook metadata exceeds the packaging budget")
            stack.extend((child, f"{path}/{i}", path) for i, child in reversed(list(enumerate(node))))
    return rows, dict(cache)
