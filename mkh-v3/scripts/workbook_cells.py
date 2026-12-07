"""Read occupied cells, ignoring worksheet dimensions declared by formatting."""

import xml.etree.ElementTree as ET

from openpyxl.worksheet._reader import WorkSheetParser

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def occupied_coordinates(sheet):
    """Independently count original XML values and formula cells."""
    total = formulas = 0
    with sheet._get_source() as stream:
        for _, elem in ET.iterparse(stream, events=["end"]):
            if elem.tag == NS + "c":
                formula = elem.find(NS + "f") is not None
                value = elem.findtext(NS + "v")
                inline = elem.find(NS + "is")
                if formula or value not in (None, "") or (inline is not None and "".join(inline.itertext())):
                    total += 1
                    formulas += int(formula)
                elem.clear()
            elif elem.tag == NS + "row":
                elem.clear()
    return total, formulas


def populated_rows(sheet, cached=False):
    # The pinned OpenPyXL reader handles shared strings, dates and Excel cell types.
    # Its public row iterator expands empty formatting ranges, so use the stream below.
    with sheet._get_source() as stream:
        book = sheet.parent
        parser = WorkSheetParser(stream, sheet._shared_strings, data_only=cached,
                                 epoch=book.epoch, date_formats=book._date_formats,
                                 timedelta_formats=book._timedelta_formats)
        for index, row in parser.parse():
            values = [cell for cell in row if cell["value"] not in (None, "")]
            if values:
                yield index, values


def sheet_contents(sheet, cell_limit):
    population, formula_count = occupied_coordinates(sheet)
    if population > cell_limit:
        raise ValueError("Worksheet exceeds the occupied-cell limit")
    values = {}
    formulas = {}
    width = 0
    for index, cells in populated_rows(sheet):
        row = values[index] = {}
        for cell in cells:
            col = cell["column"]
            width = max(width, col)
            value = cell["value"]
            if cell["data_type"] == "f":
                detail = value if isinstance(value, str) else dict(value)
                if not isinstance(value, str) and getattr(value, "text", None):
                    detail["text"] = value.text
                formulas[(index, col)] = {"formula": detail, "cached_value": None, "cached_type": None}
            else:
                row[col] = value
    if sum(map(len, values.values())) + len(formulas) != population or len(formulas) != formula_count:
        raise ValueError("Worksheet XML and typed reader disagree on source cells")
    if len(values) * width > cell_limit or width > 512:
        raise ValueError("Worksheet layout exceeds the full-table packaging limit")
    if formulas:
        for index, cells in populated_rows(sheet, cached=True):
            for cell in cells:
                col = cell["column"]
                if (index, col) in formulas:
                    value = cell["value"]
                    values[index][col] = value
                    formulas[(index, col)].update(cached_value=value, cached_type=cell["data_type"])
    rectangular = [(n, [row.get(c) for c in range(1, width + 1)]) for n, row in sorted(values.items())]
    return rectangular, formulas, population
