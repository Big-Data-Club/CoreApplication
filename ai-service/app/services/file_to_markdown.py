"""
ai-service/app/services/file_to_markdown.py

One canonical pipeline that turns any uploaded artefact (PDF, DOCX,
PPTX, XLSX, image, text) into a *normalised Markdown document*
with:

  * Real Markdown headings (so MarkdownChunker breadcrumbs work)
  * Tables in Markdown/HTML with cell structure preserved
  * Embedded images uploaded to MinIO and inlined as ![alt](url)
  * VLM-based OCR fallback for scanned PDFs (no Tesseract dependency)

This is the foundation of both:
  - Phase B: micro-lesson generation (needs structured Markdown to feed
    the splitter LLM and to keep figure references intact).
  - Phase A: smarter auto-indexing (the unified Markdown is fed back
    into the existing MarkdownChunker which already produces the
    best-quality semantic chunks in the codebase).

Returned object includes both the Markdown body and the list of
ExtractedImage records - the caller can decide whether to call the
VLM on the URLs (auto-index does it during chunking) or pass them to
the lesson splitter (micro-lesson generator).
"""
from __future__ import annotations

import io
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Optional

from app.services.image_extractor import (
    ExtractedImage,
    extract_docx_images,
    extract_pdf_images,
    render_pptx_slides,
)
from app.services.minio_storage import upload_bytes
from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


# Heuristic: a PDF page is "scanned" (no real text layer) when extracted
# text is shorter than this threshold. Tuned on Vietnamese textbook scans.
_OCR_TEXT_THRESHOLD_CHARS = 40

# Cap how many scanned pages we'll send through VLM OCR per document so
# a single 500-page scan doesn't blow the Groq budget.
_OCR_MAX_PAGES = 60

# Render scanned pages at this DPI for the VLM. 200 keeps tables readable
# while staying under 4 MB per image.
_OCR_RENDER_DPI = 200

@dataclass
class ConvertedDocument:
    markdown: str
    images: list[ExtractedImage] = field(default_factory=list)
    page_count: int = 0
    ocr_pages: int = 0
    language_hint: str = "vi"


# ── Public entry point ────────────────────────────────────────────────────────

async def convert_to_markdown(
    file_bytes: bytes,
    file_type: str,
    storage_prefix: str,
    language: str = "vi",
) -> ConvertedDocument:
    """
    Dispatch on file_type ('pdf' | 'docx' | 'pptx' | 'xlsx' | 'text' | 'image').
    `storage_prefix` is the MinIO path prefix used for any extracted assets.
    """
    file_type = (file_type or "").lower()
    if file_type == "pdf":
        return await _pdf_to_markdown(file_bytes, storage_prefix, language)
    if file_type == "docx":
        return await _docx_to_markdown(file_bytes, storage_prefix)
    if file_type == "pptx":
        return await _pptx_to_markdown(file_bytes, storage_prefix, language)
    if file_type == "xlsx":
        return await _xlsx_to_markdown(file_bytes)
    if file_type == "image":
        return await _image_to_markdown(file_bytes, storage_prefix, language)
    # Plain text / markdown - pass through (caller may already have markdown)
    text = file_bytes.decode("utf-8", errors="replace")
    return ConvertedDocument(markdown=text)


# ── PDF ───────────────────────────────────────────────────────────────────────

async def _pdf_to_markdown(
    pdf_bytes: bytes,
    storage_prefix: str,
    language: str,
) -> ConvertedDocument:
    try:
        import pymupdf
    except ImportError:
        raise ValueError("PyMuPDF is required for structured PDF preprocessing")

    images = await extract_pdf_images(pdf_bytes, storage_prefix)
    images_by_page: dict[int, list[ExtractedImage]] = {}
    for img in images:
        if img.page_number is None:
            continue
        images_by_page.setdefault(img.page_number, []).append(img)

    # ── Phase 1: sync PyMuPDF page parsing in a thread ──────────────────
    # PyMuPDF's get_text("dict") + font-size heuristics are CPU-bound and
    # block the asyncio event loop for large documents. Running in a thread
    # keeps Kafka heartbeats alive.
    import asyncio
    from dataclasses import dataclass as _dc

    @_dc
    class _PageResult:
        page_no: int
        markdown: str
        needs_ocr: bool           # page text too short -> send to VLM
        ocr_complete: bool = False

    def _sync_parse_pages() -> tuple[list[_PageResult], int]:
        try:
            doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        except Exception as exc:
            logger.error("Cannot open PDF for markdown: %s", exc)
            return [], 0

        total = len(doc)
        results: list[_PageResult] = []
        try:
            for page_idx in range(total):
                page = doc[page_idx]
                page_no = page_idx + 1
                from app.services.pdf_layout import TableLayoutNeedsOCR
                ambiguous_table = False
                try:
                    page_md = _pdf_page_to_markdown(page)
                except TableLayoutNeedsOCR:
                    page_md = ""
                    ambiguous_table = True

                has_visual = bool(page.get_images() or page.get_drawings())
                corrupt_text = page_md.count("\ufffd") / max(1, len(page_md)) > .02
                needs_ocr = ambiguous_table or (has_visual and len(page_md.strip()) < _OCR_TEXT_THRESHOLD_CHARS) or corrupt_text
                if getattr(settings, "document_ocr_mode", "auto") == "mistral" and (page_md.strip() or has_visual):
                    needs_ocr = True
                results.append(_PageResult(
                    page_no=page_no,
                    markdown=page_md,
                    needs_ocr=needs_ocr,
                ))
        finally:
            doc.close()
        return results, total

    page_results, total_pages = await asyncio.to_thread(_sync_parse_pages)

    # A preflight cap avoids paying for 60 pages and only then discovering
    # that a 61st page cannot be processed. Two workers bound rendered images.
    candidates = [page for page in page_results if page.needs_ocr]
    if len(candidates) > _OCR_MAX_PAGES:
        raise ValueError("PDF exceeds 60 OCR pages; split it before indexing")
    ocr_pages = 0
    pending = iter(candidates)
    failed = False

    async def ocr_worker():
        nonlocal ocr_pages, failed
        for page in pending:
            if failed:
                return
            try:
                markdown = await _vlm_ocr_pdf_page_from_bytes(
                    pdf_bytes=pdf_bytes, page_idx=page.page_no - 1,
                    page_no=page.page_no, storage_prefix=storage_prefix, language=language,
                )
            except Exception as exc:
                logger.warning("Page OCR failed", extra={"page": page.page_no, "error_type": type(exc).__name__})
                failed = True
                return
            if markdown is None:
                failed = True
                return
            page.markdown = markdown
            page.ocr_complete = True
            ocr_pages += 1

    if settings.vlm_enabled:
        await asyncio.gather(*(ocr_worker() for _ in range(min(2, len(candidates)))))

    # Never merge source pages: citation page numbers must survive preprocessing.
    out_parts: list[str] = []
    for pr in page_results:
        out_parts.append(f"\n\n<!-- bdc-page:{pr.page_no} -->\n\n## Trang {pr.page_no}\n\n")
        if pr.needs_ocr and not pr.ocr_complete:
            raise ValueError(f"PDF page {pr.page_no} has no usable text layer and OCR did not complete")
        out_parts.append(pr.markdown.rstrip())
        for img in images_by_page.get(pr.page_no, []):
            # Alt text is context only; a successful VLM response is still required.
            alt = re.sub(r"[\[\]\r\n]", " ", img.caption_hint or f"Hình trang {pr.page_no}")
            out_parts.append(f"\n\n![{alt}]({img.url})\n")

    return ConvertedDocument(
        markdown="".join(out_parts).strip(),
        images=images,
        page_count=total_pages,
        ocr_pages=ocr_pages,
        language_hint=language,
    )


def _pdf_page_to_markdown(page) -> str:
    """
    Convert a PyMuPDF page to Markdown using font-size heuristics:
    larger blocks become headings (## or ###), normal text becomes
    paragraphs. Keeps inline reading order via blocks=True.
    """
    from app.services.pdf_layout import page_markdown
    return page_markdown(page)


async def _vlm_ocr_pdf_page_from_bytes(
    pdf_bytes: bytes,
    page_idx: int,
    page_no: int,
    storage_prefix: str,
    language: str,
) -> Optional[str]:
    """
    Re-opens the PDF from
    raw bytes, renders one page to PNG in a background thread, then uses the native document_ocr binding (or configured VLM fallback).
    """
    import asyncio

    def _render_page() -> Optional[bytes]:
        try:
            import pymupdf
            doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
            try:
                if page_idx >= len(doc):
                    return None
                page = doc[page_idx]
                zoom = _OCR_RENDER_DPI / 72.0
                pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                png = pix.tobytes("png")
                pix = None
                return png
            finally:
                doc.close()
        except Exception as exc:
            logger.warning("OCR render failed page=%d: %s", page_no, exc)
            return None

    png_bytes = await asyncio.to_thread(_render_page)
    if not png_bytes:
        return None

    import base64
    from app.core.llm_gateway import TASK_DOCUMENT_OCR, get_gateway
    from app.core.llm_gateway.types import ChatRequest
    from app.core.llm_gateway.errors import LLMGatewayError
    from app.core.vlm import visual_response_text
    b64 = base64.b64encode(png_bytes).decode("utf-8")
    page_content = [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]
    try:
        response = await get_gateway().chat(ChatRequest(
            task=TASK_DOCUMENT_OCR, messages=[{"role": "user", "content": page_content}],
            temperature=0.0, max_tokens=1,
        ))
        logger.info("Document OCR completed", extra={"page": page_no, "model": response.model.model_name})
        return visual_response_text(response)
    except LLMGatewayError as exc:
        logger.warning("Native document OCR unavailable", extra={"page": page_no, "error_type": type(exc).__name__})
        if getattr(settings, "document_ocr_mode", "auto") == "mistral":
            return None

    try:

        prompt = (
            "Bạn nhận được ảnh chụp một trang tài liệu học thuật bị scan (không có "
            "lớp text). Hãy trích xuất TOÀN BỘ nội dung trang dưới dạng Markdown:\n"
            "- Giữ nguyên các tiêu đề lớn / nhỏ (dùng ##, ###).\n"
            "- Giữ danh sách (ordered/unordered) đúng định dạng.\n"
            "- Bảng: giữ header, đơn vị và số liệu; ô gộp dùng HTML rowspan/colspan.\n"
            "- Không bịa giá trị không đọc được; không trộn diễn giải hình vào chữ gốc.\n"
            "- KHÔNG thêm câu mở đầu kiểu 'Đây là nội dung trang…'. Bắt đầu thẳng vào nội dung.\n"
            "- Nếu trang trống, trả về chuỗi rỗng."
            if language == "vi"
            else
            "You are given a page from a scanned academic document with no text layer. "
            "Transcribe the full page as Markdown:\n"
            "- Keep heading hierarchy (##, ###).\n"
            "- Preserve ordered/unordered lists.\n"
            "- Preserve table headers, units and values; use HTML rowspan/colspan for merged cells.\n"
            "- Never invent unreadable values. Do not describe a figure as transcribed text.\n"
            "- Do not add any preamble like 'This page contains…'. Start with the content.\n"
            "- If the page is blank, return an empty string."
        )

        b64 = base64.b64encode(png_bytes).decode("utf-8")
        from app.core.llm_gateway import TASK_VLM_DESCRIBE, get_gateway
        from app.core.llm_gateway.types import ChatRequest
        from app.core.vlm import visual_response_text
        response = await get_gateway().chat(ChatRequest(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        {"type": "text", "text": prompt},
                    ],
                },
            ],
            temperature=0.0,
            max_tokens=4096,
            task=TASK_VLM_DESCRIBE,
        ))
        content = visual_response_text(response)
        if content.startswith("```markdown\n") and content.endswith("```"):
            content = content[len("```markdown\n"):-3].strip()
        return content
    except Exception as exc:
        logger.warning("VLM OCR failed page=%d: %s", page_no, exc)
        return None


# ── DOCX ──────────────────────────────────────────────────────────────────────

async def _docx_to_markdown(docx_bytes: bytes, storage_prefix: str) -> ConvertedDocument:
    """Preserve native Word paragraph/table order, merges and image relationships."""
    import asyncio
    from app.services.office_structure import docx_markdown
    images = await extract_docx_images(docx_bytes, storage_prefix, min_size_bytes=1)
    md = await asyncio.to_thread(docx_markdown, docx_bytes, images)
    return ConvertedDocument(markdown=md, images=images)


# ── PPTX ──────────────────────────────────────────────────────────────────────

async def _pptx_to_markdown(pptx_bytes: bytes, storage_prefix: str, language: str) -> ConvertedDocument:
    """
    Convert each slide to a `## Slide N: <title>` section. Inline images
    embedded in the deck are extracted to MinIO.
    """
    import asyncio
    from app.services.office_structure import pptx_markdown
    images = await render_pptx_slides(pptx_bytes, storage_prefix)
    md = await asyncio.to_thread(pptx_markdown, pptx_bytes, images)
    return ConvertedDocument(markdown=md, images=images)


# ── XLSX ──────────────────────────────────────────────────────────────────────

async def _xlsx_to_markdown(xlsx_bytes: bytes) -> ConvertedDocument:
    """Keep all accepted rows; never advertise a silently truncated sheet as indexed."""
    import asyncio
    def convert():
        import openpyxl
        from itertools import islice
        parts = []
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False, read_only=True)
        try:
            for sheet in wb.worksheets:
                parts.append(f"\n\n## Sheet: {sheet.title}\n")
                nonempty = (row for row in sheet.iter_rows(values_only=True)
                            if any(value is not None and str(value).strip() for value in row))
                rows = list(islice(nonempty, 1002))
                if len(rows) > 1001:
                    raise ValueError("Spreadsheet exceeds 1000 data rows per sheet; split it before indexing")
                if not rows:
                    continue
                cols = len(rows[0])
                line = lambda row: "| " + " | ".join(_clean_cell(value) for value in row) + " |"
                parts.extend([line(rows[0]), line(["---"] * cols)])
                parts.extend(line(row) for row in rows[1:])
        finally:
            wb.close()
        return ConvertedDocument(markdown="\n".join(parts).strip())
    return await asyncio.to_thread(convert)


def _clean_cell(value) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    return s.replace("|", "\\|").replace("\n", " ")


# ── Standalone image ──────────────────────────────────────────────────────────

async def _image_to_markdown(
    image_bytes: bytes,
    storage_prefix: str,
    language: str,
) -> ConvertedDocument:
    """A single image becomes a one-section Markdown doc with the image
    inlined; the chunker will run VLM on the URL to produce a description."""
    key = f"{storage_prefix}/img-{uuid.uuid4().hex[:8]}.png"
    rel_url = await upload_bytes(key, image_bytes, content_type="image/png")
    if not rel_url:
        return ConvertedDocument(markdown="")

    md = f"# Hình ảnh\n\n![Hình ảnh]({rel_url})\n"
    img = ExtractedImage(
        key=key, url=rel_url, page_number=1,
        order_in_page=1, mime_type="image/png",
    )
    return ConvertedDocument(markdown=md, images=[img], language_hint=language)
