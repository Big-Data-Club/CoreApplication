"""
ai-service/app/services/chunker.py
Splits documents (PDF, text, video transcript) into overlapping chunks.
Preserves metadata for Deep Link (page number, video timestamp).
Handles bilingual content (VI/EN).
"""
from __future__ import annotations

import io
import math
import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Callable, Awaitable, Optional

logger = logging.getLogger(__name__)


@dataclass
class DocumentChunk:
    text: str
    index: int
    source_type: str           # 'document' | 'video'
    page_number: int | None = None
    start_time_sec: int | None = None
    end_time_sec: int | None = None
    language: str = "vi"
    block_type: str = "text"
    heading_path: tuple[str, ...] = ()
    quality_flags: tuple[str, ...] = ()
    source_sha256: str | None = None


def sanitize_text(text: str) -> str:
    """
    Remove characters PostgreSQL UTF-8 cannot store.
    - Null bytes (0x00): extracted by PyMuPDF from some PDFs
    - Other non-printable control chars (keep \\n \\r \\t which are fine)
    """
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)


class PDFChunker:
    """
    Chunk PDF files page-by-page, then split large pages into smaller chunks.
    Preserves page_number for Deep Link.
    """

    def __init__(self, chunk_size: int = 500, overlap: int = 50):
        self.chunk_size = chunk_size
        self.overlap = overlap

    def chunk_bytes(self, pdf_bytes: bytes) -> list[DocumentChunk]:
        """Process raw PDF bytes -> list of chunks with page metadata."""
        try:
            import pymupdf  # PyMuPDF (faster, better table support)
            return self._chunk_with_pymupdf(pdf_bytes)
        except ImportError:
            logger.warning("PyMuPDF not available, falling back to pypdf")
            try:
                import pypdf
                return self._chunk_with_pypdf(pdf_bytes)
            except ImportError:
                logger.error("No PDF library available")
                return []

    def _chunk_with_pymupdf(self, pdf_bytes: bytes) -> list[DocumentChunk]:
        import pymupdf
        chunks: list[DocumentChunk] = []
        chunk_index = 0

        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        for page_num in range(len(doc)):
            page = doc[page_num]
            text = sanitize_text(page.get_text("text").strip())
            if not text:
                continue

            page_chunks = self._split_text(text)
            for chunk_text in page_chunks:
                chunk_text = sanitize_text(chunk_text.strip())
                if chunk_text:
                    chunks.append(DocumentChunk(
                        text=chunk_text,
                        index=chunk_index,
                        source_type="document",
                        page_number=page_num + 1,
                        language=detect_language(chunk_text),
                    ))
                    chunk_index += 1

        doc.close()
        return chunks

    def _chunk_with_pypdf(self, pdf_bytes: bytes) -> list[DocumentChunk]:
        import pypdf
        chunks: list[DocumentChunk] = []
        chunk_index = 0

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        for page_num, page in enumerate(reader.pages):
            text = sanitize_text((page.extract_text() or "").strip())
            if not text:
                continue

            page_chunks = self._split_text(text)
            for chunk_text in page_chunks:
                chunk_text = sanitize_text(chunk_text.strip())
                if chunk_text:
                    chunks.append(DocumentChunk(
                        text=chunk_text,
                        index=chunk_index,
                        source_type="document",
                        page_number=page_num + 1,
                        language=detect_language(chunk_text),
                    ))
                    chunk_index += 1

        return chunks

    def _split_text(self, text: str) -> list[str]:
        """
        Split text into overlapping chunks at sentence boundaries.
        Prefers sentence breaks over hard character cuts.
        """
        if len(text) <= self.chunk_size:
            return [text]

        # Split into sentences (handles both VI and EN punctuation)
        sentences = re.split(r'(?<=[.!?。！？\n])\s+', text)
        chunks: list[str] = []
        current = ""

        for sentence in sentences:
            if len(current) + len(sentence) <= self.chunk_size:
                current = (current + " " + sentence).strip()
            else:
                if current:
                    chunks.append(current)
                # Start new chunk with overlap from previous
                if current and self.overlap > 0:
                    words = current.split()
                    overlap_text = " ".join(words[-self.overlap // 5:])  # last ~10 words
                    current = (overlap_text + " " + sentence).strip()
                else:
                    current = sentence

        if current:
            chunks.append(current)

        return chunks


class DocxChunker(PDFChunker):
    """Chunk Word (.docx) files."""

    def chunk_bytes(self, docx_bytes: bytes) -> list[DocumentChunk]:
        try:
            from docx import Document
            doc = Document(io.BytesIO(docx_bytes))
            full_text = []
            for para in doc.paragraphs:
                if para.text.strip():
                    full_text.append(para.text.strip())
            
            # Also extract from tables
            for table in doc.tables:
                for row in table.rows:
                    for cell in row.cells:
                        if cell.text.strip():
                            full_text.append(cell.text.strip())

            text = "\n".join(full_text)
            raw_chunks = self._split_text(text)
            
            return [
                DocumentChunk(
                    text=sanitize_text(c),
                    index=i,
                    source_type="document",
                    page_number=1, # docx doesn't easily provide page numbers
                    language=detect_language(c)
                )
                for i, c in enumerate(raw_chunks)
            ]
        except Exception as e:
            logger.error(f"Error chunking docx: {e}")
            return []


class PptxChunker(PDFChunker):
    """Chunk PowerPoint (.pptx) files."""

    def chunk_bytes(self, pptx_bytes: bytes) -> list[DocumentChunk]:
        try:
            from pptx import Presentation
            prs = Presentation(io.BytesIO(pptx_bytes))
            chunks: list[DocumentChunk] = []
            chunk_index = 0

            for i, slide in enumerate(prs.slides):
                slide_text = []
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        slide_text.append(shape.text.strip())
                
                # Also notes
                if slide.has_notes_slide:
                    notes = slide.notes_slide.notes_text_frame.text.strip()
                    if notes:
                        slide_text.append(notes)
                
                text = "\n".join(slide_text)
                if not text:
                    continue

                slide_chunks = self._split_text(text)
                for c_text in slide_chunks:
                    chunks.append(DocumentChunk(
                        text=sanitize_text(c_text),
                        index=chunk_index,
                        source_type="document",
                        page_number=i + 1,  # slide number as page number
                        language=detect_language(c_text)
                    ))
                    chunk_index += 1
            return chunks
        except Exception as e:
            logger.error(f"Error chunking pptx: {e}")
            return []


class ExcelChunker(PDFChunker):
    """Chunk Excel (.xlsx, .xls) files."""

    def chunk_bytes(self, excel_bytes: bytes) -> list[DocumentChunk]:
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(excel_bytes), data_only=True)
            full_text = []
            for sheet in wb.worksheets:
                full_text.append(f"Sheet: {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    row_text = [str(cell) for cell in row if cell is not None]
                    if row_text:
                        full_text.append(" | ".join(row_text))
            
            text = "\n".join(full_text)
            raw_chunks = self._split_text(text)
            
            return [
                DocumentChunk(
                    text=sanitize_text(c),
                    index=i,
                    source_type="document",
                    page_number=1,
                    language=detect_language(c)
                )
                for i, c in enumerate(raw_chunks)
            ]
        except Exception as e:
            logger.error(f"Error chunking excel: {e}")
            return []


class VideoTranscriptChunker:
    """
    Chunk video transcripts with timestamp metadata.
    Supports Whisper-style transcripts (SRT or JSON with timestamps).
    Builds retrieval units around a complete spoken idea rather than arbitrary
    fixed windows.  Every unit retains an exact playable time range.
    """

    def __init__(
        self,
        segment_duration_sec: int = 90,
        overlap_sec: int = 12,
        min_segment_duration_sec: int = 35,
        target_chars: int = 1_200,
    ):
        self.segment_duration = segment_duration_sec
        self.overlap = overlap_sec
        self.min_segment_duration = min_segment_duration_sec
        self.target_chars = target_chars

    def chunk_whisper_json(self, transcript: dict) -> list[DocumentChunk]:
        """
        Process Whisper JSON transcript:
        {"segments": [{"start": 0.0, "end": 5.2, "text": "..."}, ...]}
        """
        segments = transcript.get("segments", [])
        if not segments:
            return []

        normalized: list[dict] = []
        for seg in segments:
            text = sanitize_text(str(seg.get("text", "")).strip())
            if not text:
                continue
            try:
                start = float(seg.get("start", 0))
                end = float(seg.get("end", start))
                if not math.isfinite(start) or not math.isfinite(end):
                    continue
                start = max(0.0, start)
                end = max(start, end)
            except (TypeError, ValueError):
                continue
            normalized.append({"text": text, "start": start, "end": end})
        normalized.sort(key=lambda seg: (seg["start"], seg["end"]))
        if not normalized:
            return []

        chunks: list[DocumentChunk] = []
        current: list[dict] = []

        def flush() -> None:
            if not current:
                return
            text = " ".join(part["text"] for part in current).strip()
            if not text:
                return
            chunks.append(DocumentChunk(
                text=text,
                index=len(chunks),
                source_type="video",
                start_time_sec=int(current[0]["start"]),
                end_time_sec=max(math.ceil(max(part["end"] for part in current)), int(current[0]["start"]) + 1),
                language=detect_language(text),
            ))

        for segment in normalized:
            if not current:
                current.append(segment)
                continue

            current_start = current[0]["start"]
            current_text_len = sum(len(part["text"]) + 1 for part in current)
            duration = segment["end"] - current_start
            has_min_context = segment["start"] - current_start >= self.min_segment_duration
            at_sentence_boundary = bool(re.search(r"[.!?。！？…]['\"]?$", current[-1]["text"]))
            should_flush = has_min_context and (
                duration > self.segment_duration
                or (current_text_len >= self.target_chars and at_sentence_boundary)
            )
            if should_flush:
                flush()
                # Retain actual preceding spoken segments as overlap.  The old
                # implementation changed only the timestamp, producing a
                # misleading deep link without any overlapping text.
                overlap_from = current[-1]["end"] - self.overlap
                current = [part for part in current if part["end"] >= overlap_from]
            current.append(segment)

        flush()
        return chunks

    def chunk_srt(self, srt_content: str) -> list[DocumentChunk]:
        """Parse SRT format and chunk by duration."""
        blocks = re.split(r"\n\n+", srt_content.strip())
        segments = []
        for block in blocks:
            lines = block.strip().split("\n")
            if len(lines) < 2:
                continue
            for line in lines:
                match = re.match(
                    r"(\d{2}):(\d{2}):(\d{2}),(\d+)\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d+)",
                    line,
                )
                if match:
                    h1, m1, s1, ms1, h2, m2, s2, ms2 = match.groups()
                    start = int(h1)*3600 + int(m1)*60 + int(s1)
                    end = int(h2)*3600 + int(m2)*60 + int(s2)
                    text_lines = [l for l in lines if not l.isdigit() and "-->" not in l]
                    text = sanitize_text(" ".join(text_lines).strip())
                    if text:
                        segments.append({"start": start, "end": end, "text": text})
                    break

        return self.chunk_whisper_json({"segments": segments})


def detect_language(text: str) -> str:
    """
    Simple language detection: if >30% of characters are Vietnamese-specific
    diacritics, classify as Vietnamese.
    """
    vi_chars = set("àáảãạăắặằẳẵâấầẩẫậđèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵ"
                   "ÀÁẢÃẠĂẮẶẰẲẴÂẤẦẨẪẬĐÈÉẺẼẸÊẾỀỂỄỆÌÍỈĨỊÒÓỎÕỌÔỐỒỔỖỘƠỚỜỞỠỢÙÚỦŨỤƯỨỪỬỮỰỲÝỶỸỴ")
    total = len([c for c in text if c.isalpha()])
    if total == 0:
        return "vi"
    vi_count = sum(1 for c in text if c in vi_chars)
    return "vi" if vi_count / total > 0.05 else "en"


def format_timestamp(seconds: int) -> str:
    """Convert seconds to MM:SS or HH:MM:SS string."""
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"

class MarkdownChunker(PDFChunker):   # type: ignore[name-defined]
    """Heading/page-aware prose, atomic code/figures, row-based table windows.

    Images require successful asynchronous descriptions. Sync text processing
    accepts text/tables/code only. Generated figure text remains separately typed.
    """
    _RE_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)")

    # ── Public interface ──────────────────────────────────────────────────────
 
    async def chunk_async(
        self,
        markdown_text: str,
        image_describer: Optional[Callable[[str, str], Awaitable[str]]] = None,
    ) -> list:  # list[DocumentChunk]
        """
        Full async pipeline - use this from FastAPI / auto_index_service.
        image_describer(url, alt_text) -> description string.
        """
        text = markdown_text
        # Fences are preserved by the structure parser, not sentence placeholders.
        # Image syntax inside code must never initiate network/model calls.
        text, code_blocks = self._extract_code_blocks(text)
        text = await self._process_images(text, image_describer)
        for key, value in code_blocks.items():
            text = text.replace(key, value)
        chunks = self._heading_split(text)
        return chunks
 
    def chunk_bytes(self, text_bytes: bytes) -> list:  # list[DocumentChunk]
        """
        Sync fallback - images get alt text, no VLM.
        Used by Celery process_document_task.
        """
        text = text_bytes.decode("utf-8", errors="replace")
        text, code_blocks = self._extract_code_blocks(text)
        text = self._replace_images_sync(text)
        for key, value in code_blocks.items():
            text = text.replace(key, value)
        return self._heading_split(text)
 
    # ── Step 1: code block protection ────────────────────────────────────────
 
    def _extract_code_blocks(self, text: str) -> tuple[str, dict[str, str]]:
        """Replace code blocks with placeholders; return (text, placeholder_map)."""
        placeholders: dict[str, str] = {}
        output = []
        lines = iter(text.splitlines(keepends=True))
        for line in lines:
            fence = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if not fence:
                output.append(line)
                continue
            body = [line]
            for current in lines:
                body.append(current)
                if re.fullmatch(r"\s*" + re.escape(fence.group(1)[0]) + "{" + str(len(fence.group(1))) + r",}\s*", current):
                    break
            key = f"\x00CODE_{len(placeholders)}\x00"
            placeholders[key] = "".join(body)
            output.append(key + "\n")
        return "".join(output), placeholders

    # ── Step 2: image processing ──────────────────────────────────────────────
 
    async def _process_images(
        self,
        text: str,
        image_describer: Optional[Callable],
    ) -> str:
        """Replace all ![alt](url) with VLM descriptions (concurrent)."""
        matches = list(self._RE_IMAGE.finditer(text))
        if not matches:
            return text
 
        if image_describer is None:
            return self._replace_images_sync(text)
 
        # Deduplicate within the document; a fixed worker pool bounds queued
        # model work as well as active calls. Code-image syntax is protected.
        keys = list(dict.fromkeys((m.group(2), m.group(1)) for m in matches))
        results = {}
        pending = iter(keys)
        failed = False
        from app.core.config import get_settings
        image_settings = get_settings()

        async def worker():
            nonlocal failed
            for url, alt in pending:
                if failed:
                    return
                try:
                    description = await asyncio.wait_for(
                        image_describer(url, alt), timeout=image_settings.vlm_image_timeout_seconds,
                    )
                    if not isinstance(description, str) or not description.strip() or description.strip() == alt.strip() or description.startswith("[Hình ảnh"):
                        raise ValueError("No visual description")
                    results[(url, alt)] = description
                except Exception as exc:
                    results[(url, alt)] = exc
                    failed = True
                    return

        await asyncio.gather(*(worker() for _ in range(min(image_settings.vlm_concurrency, len(keys)))))
        if failed:
            cause = next(result for result in results.values() if isinstance(result, Exception))
            raise ValueError("Document image description unavailable; see the preceding image failure") from cause
 
        # Rebuild text by replacing matches in reverse order (preserve indices)
        result = text
        for match in reversed(matches):
            url = match.group(2)
            desc = results[(url, match.group(1))]
            desc = desc.replace("</figure>", "&lt;/figure&gt;")
            replacement = f'\n\n<figure data-bdc-description="generated">\n[Mô tả hình ảnh: Nội dung do AI tạo, cần đối chiếu hình gốc. {desc}]\n![Hình gốc]({url})\n</figure>\n\n'
            result = result[: match.start()] + replacement + result[match.end() :]
 
        return result
 
    def _replace_images_sync(self, text: str) -> str:
        if self._RE_IMAGE.search(text):
            raise ValueError("Document contains images; asynchronous VLM preprocessing is required")
        return text

    # ── Boilerplate detection ──────────────────────────────────────────────────

    # Patterns that mark a chunk as boilerplate (copyright, page numbers, etc.)
    _BOILERPLATE_RES = [
        re.compile(r'Operating System Concepts', re.IGNORECASE),
        re.compile(r'Silberschatz', re.IGNORECASE),
        re.compile(r'©\s*\d{4}', re.IGNORECASE),
        re.compile(r'All\s+rights?\s+reserved', re.IGNORECASE),
        re.compile(r'^\s*\d{1,3}\s*$', re.MULTILINE),
    ]

    @classmethod
    def _is_boilerplate(cls, text: str) -> bool:
        """
        Return True if the text is predominantly academic boilerplate
        (copyright notices, page numbers, publisher attributions).
        """
        stripped = text.strip()
        if not stripped:
            return True
        # Strip all boilerplate patterns and see what remains
        cleaned = stripped
        matched = False
        for pat in cls._BOILERPLATE_RES:
            matched = matched or bool(pat.search(cleaned))
            cleaned = pat.sub('', cleaned)
        # Remove whitespace/punctuation to count real characters
        cleaned = re.sub(r'[\s\n.,;:!?\-\u2013\u2014()\[\]{}"\'\\]', '', cleaned)
        # If less than 30 chars of real content remain, it's boilerplate
        return matched and len(cleaned) < 30

    # ── Steps 4–5: heading-based semantic split ────────────────────────────────
 
    def _heading_split(self, text: str) -> list:  # list[DocumentChunk]
        """
        Split markdown at heading boundaries.
        Each resulting chunk is prefixed with its heading breadcrumb so the
        embedding knows which section this passage belongs to even without
        surrounding context.
        """
        from app.services.structured_markdown import markdown_blocks, pack_prose, table_segments

        chunks = []
        source_blocks = (block for block in markdown_blocks(text)
                         if block.kind != "text" or not self._is_boilerplate(block.text))
        for block in pack_prose(source_blocks, self.chunk_size):
            prefix = "[" + " > ".join(block.headings) + "]\n" if block.headings else ""
            if block.kind == "table":
                parts = table_segments(block.text, max(1, self.chunk_size - len(prefix)))
            elif block.kind in ("code", "figure"):
                parts = [block.text]
            else:
                if self._is_boilerplate(block.text):
                    continue
                parts = self._split_text(block.text)
            for part in parts:
                part = sanitize_text(part.strip())
                if not part:
                    continue
                flags = ("ai_generated_description",) if block.kind == "figure" else ()
                if len(prefix) + len(part) > self.chunk_size and block.kind != "text":
                    flags += ("oversized_atomic_block",)
                chunks.append(DocumentChunk(
                    text=prefix + part, index=len(chunks), source_type="document",
                    page_number=block.page, language=detect_language(part),
                    block_type=block.kind, heading_path=block.headings,
                    quality_flags=flags,
                ))

        return chunks
 
 
# ─────────────────────────────────────────────────────────────────────────────
 
 
class ImageChunker:
    """
    Handles standalone IMAGE content type.
 
    Async path: calls VLM to generate a rich description.
    Sync path:  returns a placeholder chunk (re-index later with VLM).
 
    The description is stored as a single DocumentChunk; the auto_index_service
    then runs node extraction on it just like any other text.
    """
 
    async def chunk_async(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        language: str = "vi",
    ) -> list:  # list[DocumentChunk]
        from app.core.vlm import describe_image_bytes
 
        description = await describe_image_bytes(image_bytes, language=language, mime_type=mime_type)
        if not description or description.startswith("[Hình ảnh"):
            raise ValueError("Image evidence has not been described; refusing placeholder indexing")
 
        return [
            DocumentChunk(  # type: ignore[name-defined]
                text=f"[Mô tả hình ảnh do AI tạo; đối chiếu hình gốc]\n{description}",
                index=0,
                source_type="document",
                page_number=1,
                block_type="figure",
                quality_flags=("ai_generated_description",),
                language=detect_language(description),  # type: ignore[name-defined]
            )
        ]
 
    def chunk_bytes(self, image_bytes: bytes) -> list:  # list[DocumentChunk]
        raise ValueError("Image indexing requires asynchronous VLM preprocessing")


# ─────────────────────────────────────────────────────────────────────────────
# Hierarchical (parent / child) chunking
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class HierarchicalChunkPair:
    """A parent chunk plus the children that should reference it."""
    parent_text: str
    parent_page_number: int | None
    parent_start_time_sec: int | None
    parent_end_time_sec: int | None
    parent_language: str
    children: list[DocumentChunk]


def build_hierarchical_chunks(
    flat_chunks: list[DocumentChunk],
    *,
    parent_max_chars: int = 6000,
    parent_min_children: int = 2,
) -> list[HierarchicalChunkPair]:
    """
    Group consecutive child chunks into parent windows that the RAG
    pipeline can hydrate after ANN search.

    Grouping rules (in order):
      1. Same `page_number` + total <= parent_max_chars -> keep merging.
      2. Same heading breadcrumb (the `[A > B > C]` prefix MarkdownChunker
         injects) + total <= parent_max_chars -> keep merging.
      3. For video transcripts, group by `parent_max_chars / 5 ≈ 1200 chars`
         (~5–7 minutes of speech) regardless of page number.
      4. Soft cap at parent_max_chars to avoid blowing the LLM context.

    A "parent" containing a single child is still emitted (the child can
    point at itself as parent_chunk_id NULL during storage), but downstream
    storage chooses to skip parent insertion when the parent text equals
    the only child's text. This keeps the table small.
    """
    if not flat_chunks:
        return []

    pairs: list[HierarchicalChunkPair] = []
    current_children: list[DocumentChunk] = []

    def _flush():
        if not current_children:
            return
        first = current_children[0]
        last = current_children[-1]
        # Concatenate children (drop the breadcrumb prefix on every-but-first
        # so the parent text reads naturally).
        first_text = current_children[0].text
        body_parts = [first_text]
        for ch in current_children[1:]:
            body_parts.append(_strip_breadcrumb_prefix(ch.text))
        parent_text = "\n\n".join(body_parts).strip()

        pairs.append(HierarchicalChunkPair(
            parent_text=parent_text[: parent_max_chars + 500],  # tiny slack
            parent_page_number=first.page_number,
            parent_start_time_sec=first.start_time_sec,
            parent_end_time_sec=last.end_time_sec,
            parent_language=first.language,
            children=list(current_children),
        ))

    cur_chars = 0
    cur_breadcrumb: str | None = None
    cur_page: int | None = None

    for ch in flat_chunks:
        breadcrumb = _extract_breadcrumb(ch.text)
        page = ch.page_number
        size = len(ch.text)

        # Decide whether to start a new parent
        new_parent = False
        if not current_children:
            new_parent = False
        elif cur_chars + size > parent_max_chars and len(current_children) >= parent_min_children:
            new_parent = True
        elif breadcrumb and cur_breadcrumb and breadcrumb != cur_breadcrumb \
                and cur_chars > parent_max_chars // 3:
            new_parent = True
        elif page is not None and cur_page is not None and page != cur_page:
            new_parent = True

        if new_parent:
            _flush()
            current_children = []
            cur_chars = 0
            cur_breadcrumb = None
            cur_page = None

        current_children.append(ch)
        cur_chars += size
        if breadcrumb:
            cur_breadcrumb = breadcrumb
        if page is not None:
            cur_page = page

    _flush()
    return pairs


_BREADCRUMB_RE = re.compile(r"^\[([^\]]+)\]")


def _extract_breadcrumb(text: str) -> str | None:
    m = _BREADCRUMB_RE.match(text.strip())
    return m.group(1).strip() if m else None


def _strip_breadcrumb_prefix(text: str) -> str:
    """Drop a leading `[breadcrumb]\\n` so concatenated parent text is clean."""
    return _BREADCRUMB_RE.sub("", text.strip()).lstrip("\n").strip()
