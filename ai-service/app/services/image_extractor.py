"""
ai-service/app/services/image_extractor.py

Extract embedded images from PDFs, DOCXs and PPTXs, upload them to MinIO,
and return references the markdown converter can splice back into the
generated Markdown.

A single ExtractedImage describes one image with everything needed to
both render it (`url`) and give an LLM enough context to refer to it
(`caption_hint`, page number, ordinal).
"""
from __future__ import annotations

import io
import logging
import uuid
from dataclasses import dataclass, field
from typing import Optional

from app.services.minio_storage import upload_bytes

logger = logging.getLogger(__name__)


@dataclass
class ExtractedImage:
    """Metadata for one extracted image after MinIO upload."""
    key: str                              # MinIO object key
    url: str                              # Relative URL e.g. /files/<key>
    page_number: Optional[int] = None     # PDF page or PPTX slide number
    order_in_page: int = 0
    caption_hint: str = ""                # Nearest paragraph or alt text
    width: Optional[int] = None
    height: Optional[int] = None
    mime_type: str = "image/png"
    placeholder: str = field(default="")  # Token used inside the Markdown
    page_composite: bool = False          # Full source page replaces many separate crops
    source_name: str = ""                # Office package part; avoid ordinal image guesses


def _placeholder_token(idx: int) -> str:
    return f"\x00IMG_{idx}\x00"


# ── PDF ───────────────────────────────────────────────────────────────────────

async def extract_pdf_images(
    pdf_bytes: bytes,
    storage_prefix: str,
    min_dimension: int = 80,
    max_per_page: int = 6,
) -> list[ExtractedImage]:
    """Extract one page at a time; dense pages use a bounded whole-page image.

    max_per_page is a crop threshold, not a rejection limit. A page composite
    preserves all visible figures/layout without retaining every source image
    in RAM or dropping figures after an arbitrary count.
    """
    import asyncio
    import math
    import pymupdf

    if max_per_page < 1:
        raise ValueError("max_per_page must be positive")

    @dataclass
    class RawImage:
        data: bytes
        ordinal: int
        width: int
        height: int
        caption: str
        composite: bool = False

    class PageCompositeRequired(Exception):
        pass

    def page_count():
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            return len(document)

    def extract_page(index):
        # PyMuPDF page objects never cross threads. Only one page's image
        # buffers survive until its uploads finish; no document-wide byte list.
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            page = document[index]
            page_text = page.get_text("text") or ""

            def composite():
                area = page.rect.width * page.rect.height
                if area <= 0:
                    raise ValueError("PDF page has invalid dimensions")
                zoom = min(150 / 72, math.sqrt(2_500_000 / area))
                pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                data = pix.tobytes("png")
                if len(data) > 10 * 1024 * 1024:
                    raise ValueError("PDF page render exceeds VLM input byte budget")
                return [RawImage(data, 1, pix.width, pix.height,
                    f"Toàn trang {index + 1}: các hình và bố cục gốc", True)]

            try:
                crops = []
                seen = set()
                # Unlike get_images(), this enumerates displayed images rather
                # than unused entries inherited from a shared resource dictionary.
                for info in page.get_image_info(xrefs=True):
                    xref = info.get("xref", 0)
                    if xref in seen and xref:
                        continue
                    if info["width"] < min_dimension or info["height"] < min_dimension:
                        continue
                    seen.add(xref)
                    if not xref or len(crops) >= max_per_page:
                        raise PageCompositeRequired()
                    if info["width"] * info["height"] > 16_000_000:
                        raise PageCompositeRequired()
                    pix = pymupdf.Pixmap(document, xref)
                    if pix.colorspace and pix.colorspace.n >= 4:
                        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                    data = pix.tobytes("png")
                    if len(data) > 10 * 1024 * 1024:
                        raise PageCompositeRequired()
                    crops.append(RawImage(data, len(crops) + 1, pix.width, pix.height,
                        _nearest_caption(page_text, index + 1, len(crops) + 1)))

                if page.get_drawings():
                    finder = page.find_tables()
                    table_boxes = [pymupdf.Rect(table.bbox) for table in finder.tables]
                    for rect in page.cluster_drawings():
                        if rect.width < min_dimension or rect.height < min_dimension:
                            continue
                        if any((rect & box).get_area() >= rect.get_area() * .8 for box in table_boxes):
                            continue
                        if len(crops) >= max_per_page:
                            raise PageCompositeRequired()
                        crop = (rect + (-16, -16, 16, 16)) & page.rect
                        if crop.width * crop.height * (150 / 72) ** 2 > 2_500_000:
                            raise PageCompositeRequired()
                        pix = page.get_pixmap(clip=crop, dpi=150, alpha=False)
                        crops.append(RawImage(pix.tobytes("png"), len(crops) + 1,
                            pix.width, pix.height, page.get_text("text", clip=crop).strip()[:500]))
                if sum(len(crop.data) for crop in crops) > 32 * 1024 * 1024:
                    raise PageCompositeRequired()
                return crops
            except PageCompositeRequired:
                crops.clear()
                pix = None
                return composite()

    images = []
    composites = 0
    count = await asyncio.to_thread(page_count)
    for index in range(count):
        raw_images = await asyncio.to_thread(extract_page, index)
        for raw in raw_images:
            key = f"{storage_prefix}/p{index + 1}-{raw.ordinal}-{uuid.uuid4().hex[:8]}.png"
            url = await upload_bytes(key, raw.data, content_type="image/png")
            if not url:
                raise ValueError("PDF figure storage failed; refusing incomplete indexing")
            images.append(ExtractedImage(
                key=key, url=url, page_number=index + 1, order_in_page=raw.ordinal,
                caption_hint=raw.caption, width=raw.width, height=raw.height,
                mime_type="image/png", placeholder=_placeholder_token(len(images)),
                page_composite=raw.composite,
            ))
            composites += int(raw.composite)
    logger.info("PDF image extraction complete", extra={
        "pages": count, "images": len(images), "page_composites": composites,
    })
    return images


# ── DOCX ──────────────────────────────────────────────────────────────────────

async def extract_docx_images(
    docx_bytes: bytes,
    storage_prefix: str,
    min_size_bytes: int = 4 * 1024,
) -> list[ExtractedImage]:
    """
    Pull embedded images out of Office zip archives. DOCX stores them in
    `word/media`, while PPTX stores them in `ppt/media`; supporting both is
    essential for image-only slide decks that have no selectable text.
    """
    images: list[ExtractedImage] = []
    try:
        import zipfile
    except ImportError:
        return []

    try:
        with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
            media_names = [
                n for n in zf.namelist()
                if n.startswith(("word/media/", "ppt/media/"))
            ]
            for idx, name in enumerate(media_names):
                try:
                    raw = zf.read(name)
                except Exception:
                    continue
                if len(raw) < min_size_bytes:
                    continue

                ext = name.rsplit(".", 1)[-1].lower() or "png"
                mime_map = {
                    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                    "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
                    "svg": "image/svg+xml",
                }
                mime = mime_map.get(ext, "application/octet-stream")
                key = f"{storage_prefix}/img-{idx + 1}-{uuid.uuid4().hex[:8]}.{ext}"
                rel_url = await upload_bytes(key, raw, content_type=mime)
                if not rel_url:
                    raise ValueError("Office figure storage failed; refusing incomplete indexing")

                images.append(ExtractedImage(
                    key=key,
                    url=rel_url,
                    page_number=None,
                    order_in_page=idx + 1,
                    caption_hint="",
                    mime_type=mime,
                    placeholder=_placeholder_token(len(images)),
                    source_name=name,
                ))
    except Exception as exc:
        logger.warning("Office image extract failed: %s", exc)
        raise ValueError("Office image extraction did not complete") from exc

    logger.info("Office image extraction: %d images uploaded", len(images))
    return images


# ── PPTX (whole-slide render) ─────────────────────────────────────────────────

async def render_pptx_slides(
    pptx_bytes: bytes,
    storage_prefix: str,
) -> list[ExtractedImage]:
    """
    PPTX shapes lose layout context once flattened to text; instead render
    each slide as a PNG via LibreOffice headless if available, otherwise
    just pull embedded media from the archive.

    Falls back to media extraction when LibreOffice is missing (typical
    in slim Docker images) - the markdown converter still gets the inline
    images, just no whole-slide thumbnails.
    """
    images = await extract_docx_images(pptx_bytes, storage_prefix, min_size_bytes=1)
    return images


# ── helpers ───────────────────────────────────────────────────────────────────

def _nearest_caption(page_text: str, page_no: int, ord_no: int) -> str:
    """
    Best-effort caption hint: look for a 'Hình <n>'/'Figure <n>' marker in
    the page text and return the surrounding line. Used purely as context
    for the VLM and for the LLM lesson-splitter.
    """
    if not page_text:
        return ""
    for line in page_text.splitlines():
        ll = line.strip().lower()
        if ll.startswith(("hình ", "figure ", "fig.", "fig ", "biểu đồ ", "sơ đồ ")):
            return line.strip()[:200]
    return ""
