"""Inventory visual text markup after comparing annotation objects in two PDF readers."""

import io


def text_markups(raw, page_numbers):
    import fitz
    from pypdf import PdfReader

    pdf = PdfReader(io.BytesIO(raw))
    verified = []
    with fitz.open(stream=raw, filetype="pdf") as original:
        if len(original) != len(pdf.pages):
            raise ValueError("PDF readers disagree on the physical page count")
        for number in sorted(page_numbers):
            primary = original[number - 1]
            secondary = pdf.pages[number - 1]
            pypdf_items = {ref.idnum: ref.get_object() for ref in secondary.get("/Annots", [])}
            objects = list(primary.annots() or [])
            allowed = {obj.xref for obj in objects}
            for key, annotation in pypdf_items.items():
                if key not in allowed and (annotation.get("/Subtype") != "/Popup"
                        or getattr(annotation.get("/Parent"), "idnum", None) not in allowed
                        or annotation.get("/Contents") or annotation.get("/A")):
                    raise ValueError("Unverified PDF annotation or content-bearing popup")
            for obj in objects:
                annotation = pypdf_items[obj.xref]
                kind = obj.type[1]
                if (kind not in {"Highlight", "Underline", "Squiggly", "StrikeOut"}
                        or annotation.get("/Subtype") != "/" + kind
                        or obj.info.get("content") or annotation.get("/Contents") or annotation.get("/A")):
                    raise ValueError("Annotation contains content or actions beyond verified text markup")
                rect = fitz.Rect(*[float(x) for x in annotation["/Rect"]]) * primary.transformation_matrix
                if max(abs(x - y) for x, y in zip(rect, obj.rect, strict=True)) > 1:
                    raise ValueError("PDF readers disagree on annotation location")
                verified.append({"page": number, "xref": obj.xref, "kind": kind, "bounds": [round(x, 2) for x in rect],
                                 "marked_text": primary.get_textbox(rect).strip()})
    return verified
