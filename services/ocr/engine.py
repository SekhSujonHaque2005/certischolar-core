"""Bounded CPU OCR process. Input is one scanned document on stdin."""

import argparse
import csv
import io
import json
import math
import re
import subprocess
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from statistics import median

import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 10_000_000
MAX_PAGES = 10
MAX_LINES = 150
MIN_CONFIDENCE = 0.82
Image.MAX_IMAGE_PIXELS = MAX_PIXELS

ONNX_MODELS = {
    "en": ("PP-OCRv6_det_tiny.onnx", "PP-OCRv6_rec_tiny.onnx"),
    "devanagari": ("ch_PP-OCRv5_det_mobile.onnx", "devanagari_PP-OCRv5_rec_mobile.onnx"),
}


def cap(text):
    return "".join(character for character in text if character.isprintable() or character in "\n\t")[:8000].strip()


def contains_script(text, low, high):
    return any(low <= ord(character) <= high for character in text)


def pdf_results(data, languages, model_dir):
    with pdfium.PdfDocument(data) as pdf:
        if len(pdf) > MAX_PAGES:
            return [], "PAGE_LIMIT"
        pages = []
        reason = ""
        engines = {}
        for index in range(len(pdf)):
            with closing(pdf[index]) as page:
                with closing(page.get_textpage()) as text_page:
                    text = cap(text_page.get_text_bounded().replace("\r\n", "\n"))
                # Scanned PDFs may carry an unreliable hidden OCR layer. Prefer image
                # recognition when the page contains raster images.
                has_images = next(page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE], max_depth=3), None) is not None
                if not has_images and sum(character.isalnum() for character in text) >= 30:
                    pages.append(page_record(index + 1, text, "pdfium-text", "und"))
                    continue
                width, height = page.get_size()
                if width <= 0 or height <= 0:
                    return pages, "UNREADABLE_INPUT"
                scale = min(2.5, ((MAX_PIXELS - 10000) / (width * height)) ** 0.5)
                with closing(page.render(scale=scale)) as bitmap:
                    image = bitmap.to_pil().convert("RGB")
                result, page_reason = image_ocr(index + 1, image, languages, model_dir, engines)
                pages.append(result)
                reason = reason or page_reason
        return pages, reason


def normalized_box(left, top, right, bottom, width, height):
    return [round(min(1.0, max(0.0, value / size)), 5)
            for value, size in ((left, width), (top, height), (right, width), (bottom, height))]


def line_result(text, confidence, box):
    return {"text": cap(text)[:400], "confidence": round(min(1.0, max(0.0, confidence)), 4), "box": box}


def tesseract(image, languages):
    png = io.BytesIO()
    image.save(png, format="PNG")
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", languages, "--psm", "3", "tsv"],
        input=png.getvalue(), capture_output=True, timeout=12, check=True,
    )
    lines = defaultdict(list)
    for row in csv.DictReader(io.StringIO(result.stdout.decode("utf-8")), delimiter="\t",
                              quoting=csv.QUOTE_NONE):
        if row["level"] == "5" and row["text"].strip() and float(row["conf"]) >= 0:
            lines[(row["block_num"], row["par_num"], row["line_num"])].append(row)
    output = []
    for words in list(lines.values())[:MAX_LINES]:
        x, y = min(int(w["left"]) for w in words), min(int(w["top"]) for w in words)
        right, bottom = max(int(w["left"]) + int(w["width"]) for w in words), max(
            int(w["top"]) + int(w["height"]) for w in words
        )
        output.append(line_result(
            " ".join(w["text"] for w in words), sum(float(w["conf"]) for w in words) / (100 * len(words)),
            normalized_box(x, y, right, bottom, *image.size),
        ))
    return output


def onnx_engine(language, model_dir, *, download=False):
    from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR

    if download:
        model_dir.mkdir(parents=True, exist_ok=True)
    detector, recognizer = [model_dir / name for name in ONNX_MODELS[language]]
    if not download and not (detector.is_file() and recognizer.is_file()):
        raise FileNotFoundError("Configured CPU model files are missing.")
    version = OCRVersion.PPOCRV5 if language == "devanagari" else OCRVersion.PPOCRV6
    size = ModelType.MOBILE if language == "devanagari" else ModelType.TINY
    params = {
        "Det.engine_type": EngineType.ONNXRUNTIME, "Rec.engine_type": EngineType.ONNXRUNTIME,
        "Det.ocr_version": version, "Rec.ocr_version": version,
        "Det.model_type": size, "Rec.model_type": size,
        "Det.lang_type": "multi" if language == "devanagari" else "en",
        "Rec.lang_type": language,
        "EngineConfig.onnxruntime.intra_op_num_threads": 1,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    }
    if download:
        params["Global.model_root_dir"] = str(model_dir)
    else:
        params.update({"Det.model_path": str(detector), "Rec.model_path": str(recognizer)})
    return RapidOCR(params=params)


def recognize_onnx(image, engine):
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    array = np.asarray(image)
    width, height = image.size
    preview_scale = min(1.0, 800 / max(width, height))
    preview = cv2.resize(array, (max(1, int(width * preview_scale)), max(1, int(height * preview_scale))))
    edges = cv2.Canny(cv2.cvtColor(preview, cv2.COLOR_RGB2GRAY), 70, 150)
    segments = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=45, minLineLength=45, maxLineGap=12)
    angles = []
    if segments is not None:
        for x1, y1, x2, y2 in segments.reshape(-1, 4):
            if x2 != x1:
                angle = math.degrees(math.atan((y2 - y1) / (x2 - x1)))
                if abs(angle) <= 12:
                    angles.append(angle)
    inverse = None
    if len(angles) >= 3 and abs(angle := median(angles)) >= 1:
        transform = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
        inverse = cv2.invertAffineTransform(transform)
        array = cv2.warpAffine(array, transform, (width, height), borderValue=(255, 255, 255))
    output = engine(array, use_cls=False)
    if output.boxes is None or output.txts is None:
        return []
    lines = []
    for box, text, score in list(zip(output.boxes, output.txts, output.scores))[:MAX_LINES]:
        if inverse is not None:
            box = cv2.transform(box[None, :, :].astype(np.float32), inverse)[0]
        coords = normalized_box(min(box[:, 0]), min(box[:, 1]), max(box[:, 0]), max(box[:, 1]), width, height)
        lines.append(line_result(text, score, coords))
    return lines


def confidence(lines):
    return round(sum(line["confidence"] for line in lines) / len(lines), 4) if lines else 0.0


def page_record(number, text, engine, language, lines=()):
    return {
        "page": number, "engine": engine, "language": language, "text": cap(text),
        "confidence": confidence(lines) if engine != "pdfium-text" else None, "lines": list(lines),
    }


def image_ocr(number, image, languages, model_dir, engines):
    image = ImageOps.autocontrast(ImageOps.grayscale(image)).convert("RGB")
    lines = tesseract(image, languages)
    text = "\n".join(line["text"] for line in lines)
    baseline = page_record(number, text, "tesseract", languages, lines)
    if len(text) >= 20 and confidence(lines) >= MIN_CONFIDENCE:
        return baseline, ""

    if model_dir and not contains_script(text, 0x0A00, 0x0A7F):
        language = "devanagari" if contains_script(text, 0x0900, 0x097F) or languages == "hin" else "en"
        if language not in engines:
            engines[language] = onnx_engine(language, model_dir)
        fallback = recognize_onnx(image, engines[language])
        if fallback and confidence(fallback) > confidence(lines):
            engine_name = "pp-ocrv5-mobile-onnx" if language == "devanagari" else "pp-ocrv6-tiny-onnx"
            text = "\n".join(line["text"] for line in fallback)
            # OCR fallback output remains provisional pending a profile or reviewer check.
            return page_record(number, text, engine_name, language, fallback), "FALLBACK_REVIEW"

    return baseline, "LOW_CONFIDENCE" if text else "NO_READABLE_TEXT"


def run(data, mime, languages, model_dir):
    if mime == "application/pdf":
        try:
            pages, reason = pdf_results(data, languages, model_dir)
        except pdfium.PdfiumError:
            return {"pages": [], "reason": "UNREADABLE_INPUT"}
    else:
        try:
            with Image.open(io.BytesIO(data)) as source:
                if source.width * source.height > MAX_PIXELS:
                    return {"pages": [], "reason": "PIXEL_LIMIT"}
                image = ImageOps.exif_transpose(source).convert("RGB")
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
            return {"pages": [], "reason": "UNREADABLE_INPUT"}
        page, reason = image_ocr(1, image, languages, model_dir, {})
        pages = [page]
    return {"pages": pages, "reason": reason or ("" if pages else "NO_READABLE_TEXT")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mime", nargs="?", choices=["application/pdf", "image/png", "image/jpeg"])
    parser.add_argument("--languages", default="eng+hin+pan")
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--prepare-models", action="store_true")
    args = parser.parse_args()
    if args.prepare_models:
        if not args.model_dir:
            parser.error("--prepare-models requires --model-dir")
        import numpy as np
        for language in ONNX_MODELS:
            engine = onnx_engine(language, args.model_dir, download=True)
            sample = Image.new("RGB", (300, 100), "white")
            ImageDraw.Draw(sample).text((20, 30), "DOCUMENT NUMBER 123456", fill="black", font_size=18)
            engine(np.asarray(sample), use_cls=False, use_det=True, use_rec=False)
            engine(np.asarray(sample), use_cls=False, use_det=False, use_rec=True)
            if any(not (args.model_dir / model).is_file() for model in ONNX_MODELS[language]):
                raise RuntimeError(f"Missing OCR assets for {language}.")
        return
    if not args.mime or not re.fullmatch(r"[a-z]{3}(?:\+[a-z]{3}){0,5}", args.languages):
        parser.error("Provide a supported MIME type and up to six Tesseract language codes.")
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        sys.exit("Invalid document size.")
    print(json.dumps(run(data, args.mime, args.languages, args.model_dir), ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    main()
