"""Corroborate scanned text against two independent OCR engines and page geometry."""

import csv
import hashlib
import io
import os
import subprocess
import unicodedata


# RapidAI/RapidOCR v3.10.0, onnx/PP-OCRv5/rec/latin_PP-OCRv5_rec_mobile.onnx.
OCR_RECOGNIZER_SHA256 = "b20bd37c168a570f583afbc8cd7925603890efbcdc000a59e22c269d160b5f5a"


def rapid_reader(model):
    from rapidocr_onnxruntime import RapidOCR

    with model.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != OCR_RECOGNIZER_SHA256:
            raise ValueError("The OCR recognizer does not match the reviewed model")
    return RapidOCR(rec_model_path=str(model), rec_img_shape=[3, 48, 320],
                    intra_op_num_threads=1, inter_op_num_threads=1, text_score=0.65)


def tess_words(image, language):
    output = io.BytesIO()
    image.save(output, format="PNG")
    result = subprocess.run(["tesseract", "stdin", "stdout", "-l", language, "--psm", "3",
                             "-c", "tessedit_create_tsv=1"], input=output.getvalue(),
                            capture_output=True, check=True, timeout=30, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    table = csv.DictReader(io.StringIO(result.stdout.decode("utf-8")), delimiter="\t", quoting=csv.QUOTE_NONE)
    if not {"text", "left", "top", "width", "height", "conf"}.issubset(table.fieldnames or []):
        raise ValueError("Tesseract returned no TSV word geometry")
    tokens = []
    for cell in table:
        if word := (cell.get("text") or "").strip():
            x = int(cell["left"]) + int(cell["width"]) / 2
            y = int(cell["top"]) + int(cell["height"]) / 2
            tokens.append((x, y, word, float(cell["conf"])))
    return tokens


def normalized(value):
    return " ".join(unicodedata.normalize("NFC", value).split())


def corroborate(box, value, score, words):
    left = min(x for x, _ in box)
    right = max(x for x, _ in box)
    top = min(y for _, y in box)
    bottom = max(y for _, y in box)
    matches = sorted((x, y, word, conf) for x, y, word, conf in words if left <= x <= right and top <= y <= bottom)
    if (score < .92 or not matches or min(w[3] for w in matches) < 60
            or sum(w[3] for w in matches) / len(matches) < 88):
        return None
    text = normalized(value)
    if text != normalized(" ".join(w[2] for w in matches)):
        return None
    return (left, top, right, bottom), text


def read_page(page, reader, language, scale=2.7):
    import numpy as np

    bitmap = page.render(scale=scale)
    try:
        image = bitmap.to_pil().convert("RGB")
        words = tess_words(image, language)
        observations, _ = reader(np.asarray(image), use_cls=False)
        observations = observations or []
        confirmed = []
        for box, value, score in observations:
            match = corroborate(box, value, score, words)
            if match:
                location, text = match
                confirmed.append(([round(value / scale, 2) for value in location], text))
        confirmed.sort(key=lambda result: (result[0][1], result[0][0]))
        return confirmed, len(observations) - len(confirmed)
    finally:
        bitmap.close()


def stage_searchable_lines(source, observations, canon):
    import base64
    import gzip
    import json

    from document_vectors import encode
    from scripts.build_document import keywords, publishable

    document = source["document_snapshot"]
    rights = document["rights"]
    if rights["scope"] != "whole_work" or rights["upstream_sha256"] != source["upstream_checksum"]:
        raise ValueError("Optical text requires whole-work rights for the registered original")
    archive = canon / "documents" / (document["sha256"] + ".json.gz")
    with gzip.open(archive, "rt") as file:
        package = json.load(file)
    paths = {}
    for passage in package["passages"]:
        paths.setdefault(passage["page"], passage["path"])
    additions = []
    for page, data in sorted(observations.items()):
        if not 1 <= page <= package["pages"]:
            raise ValueError("Optical passage falls outside the original edition")
        for box, value in data.get("added", []):
            if sum(ch.isalnum() for ch in value) < 4:
                continue
            anchor = "-".join(str(round(coordinate * 100)) for coordinate in box)
            path = paths.get(page, [])
            vector = encode(" / ".join(path[-2:]) + "\n" + value)
            additions.append({"locator": f"PDF p. {page} · verified OCR {anchor}", "page": page,
                              "path": path, "text": value, "kind": "original_passage",
                              "method": "Corroborated PDFium rendering, Tesseract and PP-OCR",
                              "topics": keywords(value, 5),
                              "embedding": base64.b64encode(vector.astype("<f2").tobytes()).decode()})
    if not additions:
        return source, 0
    all_sections = [*package["passages"], *additions]
    if len(all_sections) != len({section["locator"] for section in all_sections}):
        raise ValueError("Duplicate original citation or OCR locator")
    package["passages"] = sorted(all_sections, key=lambda section: section["page"])
    result = publishable(source, package, rights, canon)
    result["document_snapshot"]["verified_ocr_lines_added"] = len(additions)
    result["document_snapshot"]["ocr_recognizer_sha256"] = OCR_RECOGNIZER_SHA256
    return result, len(additions)
