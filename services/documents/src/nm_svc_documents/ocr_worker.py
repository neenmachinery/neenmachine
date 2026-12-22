"""Isolated Darwin OCR child worker (`python -I -B -m nm_svc_documents.ocr_worker`).

Runs Apple Vision (`VNRecognizeTextRequest`, accurate mode, Revision 3), PDFKit,
and ImageIO in memory over lazy-imported PyObjC (safe to import on Linux without
macOS frameworks). Speaks Wire Contract v1 on stdin/stdout only; zero temp files.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import asdict
from typing import Any

from . import ocr
from .errors import OCR_CHILD_ERROR_CODES, OCRError

_VISION_LOADED = False
_MIME_UTIS: dict[str, frozenset[str]] = {
    "image/png": frozenset({"public.png"}),
    "image/jpeg": frozenset({"public.jpeg"}),
    "image/heic": frozenset({"public.heic", "public.heif"}),
    "image/heif": frozenset({"public.heif", "public.heic"}),
    "image/webp": frozenset({"org.webmproject.webp"}),
}


def _sanitize_utf8(text: str) -> str:
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _prop_int(props: Any, key: Any, default: int) -> int:
    try:
        return int(props.get(key, default))
    except TypeError, ValueError:
        return default


def _load_vision() -> tuple[Any, Any]:
    global _VISION_LOADED
    import objc

    if not _VISION_LOADED:
        objc.loadBundle(
            "Vision",
            {},
            bundle_path="/System/Library/Frameworks/Vision.framework",
            scan_classes=False,
        )
        objc.registerMetaDataForSelector(
            b"VNImageRequestHandler",
            b"performRequests:error:",
            {
                "retval": {"type": objc._C_NSBOOL},
                "arguments": {3: {"type_modifier": objc._C_OUT}},
            },
        )
        _VISION_LOADED = True
    return (
        objc.lookUpClass("VNRecognizeTextRequest"),
        objc.lookUpClass("VNImageRequestHandler"),
    )


def _vision_recognize_cgimage(cgimage: Any, orientation: int = 1) -> tuple[str, float]:
    import objc

    request_cls, handler_cls = _load_vision()
    with objc.autorelease_pool():
        request = request_cls.alloc().init()
        request.setRecognitionLevel_(0)  # VNRequestTextRecognitionLevelAccurate
        request.setUsesLanguageCorrection_(True)
        request.setRevision_(3)  # VNRecognizeTextRequestRevision3

        handler = handler_cls.alloc().initWithCGImage_orientation_options_(
            cgimage, orientation, {}
        )
        ok, _err = handler.performRequests_error_([request], None)
        if not ok:
            raise OCRError("vision_failed")

        lines: list[str] = []
        confs: list[float] = []
        for obs in request.results() or ():
            top = obs.topCandidates_(1)
            if top and len(top) > 0:
                cand = top[0]
                text = _sanitize_utf8(str(cand.string())).strip()
                if text:
                    lines.append(text)
                    conf = float(cand.confidence())
                    if math.isfinite(conf):
                        confs.append(min(1.0, max(0.0, conf)))
        return "\n".join(lines), (round(sum(confs) / len(confs), 4) if confs else 0.0)


def _decode_image_and_ocr(
    data: bytes, mime: str, started: float, deadline: float
) -> ocr.OCRResult:
    import Foundation
    import objc
    import Quartz

    expected_utis = _MIME_UTIS.get(mime)
    if expected_utis is None:
        raise OCRError("unsupported_mime")

    with objc.autorelease_pool():
        nsdata = Foundation.NSData.dataWithBytes_length_(data, len(data))
        src = Quartz.CGImageSourceCreateWithData(nsdata, None)
        if src is None or Quartz.CGImageSourceGetCount(src) < 1:
            raise OCRError("corrupt_image")
        src_type = Quartz.CGImageSourceGetType(src)
        if src_type is None or str(src_type) not in expected_utis:
            raise OCRError("corrupt_image")

        props = Quartz.CGImageSourceCopyPropertiesAtIndex(src, 0, None) or {}
        width = _prop_int(props, Quartz.kCGImagePropertyPixelWidth, 0)
        height = _prop_int(props, Quartz.kCGImagePropertyPixelHeight, 0)
        orientation = _prop_int(props, Quartz.kCGImagePropertyOrientation, 1)
        orientation = orientation if 1 <= orientation <= 8 else 1
        if width <= 0 or height <= 0:
            raise OCRError("corrupt_image")
        if (
            width > ocr.MAX_IMAGE_DIM
            or height > ocr.MAX_IMAGE_DIM
            or width * height > ocr.MAX_IMAGE_PIXELS
        ):
            raise OCRError("image_dimensions_exceeded")

        opts = {
            Quartz.kCGImageSourceShouldCache: False,
            Quartz.kCGImageSourceShouldCacheImmediately: False,
        }
        cgimage = Quartz.CGImageSourceCreateImageAtIndex(src, 0, opts)
        if cgimage is None:
            raise OCRError("corrupt_image")
        if time.monotonic() > deadline:
            raise OCRError("ocr_timeout")

        p_start = time.monotonic()
        text, conf = _vision_recognize_cgimage(cgimage, orientation)
        truncated = len(text) > ocr.MAX_OUTPUT_CHARS
        text = text[: ocr.MAX_OUTPUT_CHARS] if truncated else text
        p_ms = round((time.monotonic() - p_start) * 1000.0, 2)

    return ocr.OCRResult(
        mime,
        1,
        (ocr.PageOCR(1, "vision", text, conf, p_ms),),
        text,
        truncated,
        round((time.monotonic() - started) * 1000.0, 2),
        ocr._current_peak_rss_mb(),
        "pyobjc",
    )


def _render_pdf_page_cgimage(page: Any) -> Any:
    import Quartz

    bounds = page.boundsForBox_(Quartz.kPDFDisplayBoxMediaBox)
    pt_w, pt_h = float(bounds.size.width), float(bounds.size.height)
    if not (math.isfinite(pt_w) and math.isfinite(pt_h)) or pt_w <= 0 or pt_h <= 0:
        raise OCRError("corrupt_pdf")
    scale = ocr.RENDER_DPI / 72.0
    max_side = max(pt_w * scale, pt_h * scale)
    if max_side > ocr.MAX_RENDER_DIM:
        scale *= ocr.MAX_RENDER_DIM / max_side
    px_w, px_h = max(1, round(pt_w * scale)), max(1, round(pt_h * scale))
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(
        None, px_w, px_h, 8, px_w * 4, cs, Quartz.kCGImageAlphaPremultipliedLast
    )
    if ctx is None:
        raise OCRError("render_failed")
    Quartz.CGContextSetRGBFillColor(ctx, 1.0, 1.0, 1.0, 1.0)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, px_w, px_h))
    Quartz.CGContextScaleCTM(ctx, scale, scale)
    Quartz.CGContextTranslateCTM(ctx, -bounds.origin.x, -bounds.origin.y)
    page.drawWithBox_toContext_(Quartz.kPDFDisplayBoxMediaBox, ctx)
    img = Quartz.CGBitmapContextCreateImage(ctx)
    if img is None:
        raise OCRError("render_failed")
    return img


def _open_pdf(data: bytes, max_pages: int) -> tuple[Any, int]:
    import Foundation
    import Quartz

    nsdata = Foundation.NSData.dataWithBytes_length_(data, len(data))
    doc = Quartz.PDFDocument.alloc().initWithData_(nsdata)
    if doc is None:
        raise OCRError("corrupt_pdf")
    if doc.isLocked():
        raise OCRError("password_protected_pdf")
    page_count = int(doc.pageCount())
    if page_count <= 0:
        raise OCRError("corrupt_pdf")
    if page_count > max_pages:
        raise OCRError("page_limit_exceeded")
    return doc, page_count


def _ocr_pdf_page(page: Any) -> tuple[str, str, float]:
    raw_embedded = page.string()
    embedded = _sanitize_utf8(str(raw_embedded)).strip() if raw_embedded else ""
    if len(embedded) >= ocr.EMBEDDED_TEXT_MIN_CHARS:
        return "embedded", embedded, 1.0
    text, conf = _vision_recognize_cgimage(_render_pdf_page_cgimage(page), 1)
    return "vision", text, conf


def _decode_pdf_and_ocr(
    data: bytes, *, max_pages: int, started: float, deadline: float
) -> ocr.OCRResult:
    import objc

    pages_out: list[ocr.PageOCR] = []
    chunks: list[str] = []
    joined_chars = 0
    truncated = False

    with objc.autorelease_pool():
        doc, page_count = _open_pdf(data, max_pages)
        for idx in range(page_count):
            if time.monotonic() > deadline:
                raise OCRError("ocr_timeout")
            p_start = time.monotonic()
            with objc.autorelease_pool():
                page = doc.pageAtIndex_(idx)
                if page is None:
                    raise OCRError("corrupt_pdf")
                source, text, conf = _ocr_pdf_page(page)
            sep_len = 2 if (chunks and text) else 0
            remaining = ocr.MAX_OUTPUT_CHARS - joined_chars - sep_len
            if text and len(text) > remaining:
                text = text[: max(0, remaining)]
                truncated = True
            if text:
                chunks.append(text)
                joined_chars += sep_len + len(text)
            p_ms = round((time.monotonic() - p_start) * 1000.0, 2)
            pages_out.append(ocr.PageOCR(idx + 1, source, text, conf, p_ms))  # type: ignore[arg-type]
            if truncated:
                break

    return ocr.OCRResult(
        "application/pdf",
        page_count,
        tuple(pages_out),
        "\n\n".join(chunks),
        truncated,
        round((time.monotonic() - started) * 1000.0, 2),
        ocr._current_peak_rss_mb(),
        "pyobjc",
    )


def recognize_darwin(
    data: bytes,
    mime: str,
    *,
    max_bytes: int = ocr.MAX_OCR_BYTES,
    max_pages: int = ocr.MAX_OCR_PAGES,
    timeout_seconds: float = ocr.DEFAULT_TIMEOUT_SECONDS,
) -> ocr.OCRResult:
    """Execute local Apple Vision/PDFKit/ImageIO OCR in memory on Darwin."""
    started = time.monotonic()
    deadline = started + float(timeout_seconds)
    raw = ocr.validate_ocr_request(
        data,
        mime,
        max_bytes=max_bytes,
        max_pages=max_pages,
        timeout_seconds=timeout_seconds,
    ).tobytes()
    if mime == "application/pdf":
        return _decode_pdf_and_ocr(
            raw, max_pages=max_pages, started=started, deadline=deadline
        )
    if mime in ocr.OCR_IMAGE_MIMES:
        return _decode_image_and_ocr(raw, mime, started, deadline)
    raise OCRError("unsupported_mime")


def _emit_json(payload: dict[str, Any]) -> bool:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n"
        sys.stdout.buffer.write(encoded.encode("utf-8", errors="strict"))
        sys.stdout.buffer.flush()
    except OSError, ValueError:
        return False
    return True


def run_worker_cli(argv: list[str] | None = None) -> int:
    """Child entry point for Wire Contract v1 OCR execution."""
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--mime", required=True)
    parser.add_argument("--max-bytes", type=int, default=ocr.MAX_OCR_BYTES)
    parser.add_argument("--max-pages", type=int, default=ocr.MAX_OCR_PAGES)
    parser.add_argument("--timeout", type=float, default=ocr.DEFAULT_TIMEOUT_SECONDS)
    try:
        args = parser.parse_args(argv)
    except argparse.ArgumentError, SystemExit:
        return 1
    if not (1 <= args.max_bytes <= ocr.MAX_OCR_BYTES):
        return 1

    try:
        data = sys.stdin.buffer.read(args.max_bytes + 1)
        result = recognize_darwin(
            data,
            args.mime,
            max_bytes=args.max_bytes,
            max_pages=args.max_pages,
            timeout_seconds=args.timeout,
        )
    except OCRError as exc:
        if exc.code in OCR_CHILD_ERROR_CODES and _emit_json(
            {"schema_version": ocr.WIRE_SCHEMA_VERSION, "error_code": exc.code}
        ):
            return ocr.STRUCTURED_ERROR_EXIT_CODE
        return 1
    except Exception:  # noqa: BLE001 - fail closed without leaking internals
        return 1

    return (
        0
        if _emit_json({"schema_version": ocr.WIRE_SCHEMA_VERSION, **asdict(result)})
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(run_worker_cli())
