# Structured document preprocessing and managed OCR

Status: implemented locally; production rollout and provider-quality evaluation pending.
Owner: AI service / document worker.

## Problem

Plain text flattening loses table cells, column order and visual evidence. The
previous Markdown path could split tables at sentence boundaries, merge source
pages, drop short substantive passages and treat image alt text as a successful
description. A successful vector write is not evidence that extraction was correct.

## Decision

- Reuse the pinned PyMuPDF/python-docx/python-pptx/openpyxl dependencies rather
  than add another layout model to every AI process. Table geometry excludes
  duplicated table text from native PDF prose. A conservative two-column reading
  order heuristic handles disjoint columns; it is not a general layout guarantee.
- Carry explicit page markers into `DocumentChunk.page_number`. Parent passages
  do not cross known page boundaries. Pack adjacent short prose only within the
  same page/heading; retain code, figures and HTML tables as separate units.
- Split Markdown tables by complete rows with repeated headers. HTML windows
  repeat declared headers/captions and retain rowspan-connected row groups. Word/PowerPoint
  merged cells retain HTML spans; ambiguous native PDF cells request OCR instead
  of filling missing values. Atomic blocks may exceed the target chunk size and
  are marked `oversized_atomic_block`. Before passage embedding/cache lookup,
  the loaded model's actual tokenizer checks its sequence limit without
  truncation. An oversized indivisible row/code block fails rather than storing
  a vector that represents only its beginning.
- Native OCR uses Gateway task `document_ocr` and protocol `mistral_ocr`, calling
  `/v1/ocr` with one rendered page in a data URL. It uses the normal managed keys,
  retries, health tracking and usage logging. No separate parser API key exists.
  Bootstrap activates previously catalog-only OCR rows once and seeds
  `mistral-ocr-latest` for the new task. Later admin disables/overrides are retained.
- OCR table placeholders are replaced with their returned HTML content. Missing
  tables or invalid page structures fail explicitly. OCR input is inline only;
  the adapter never fetches caller-provided file URLs or follows redirects.
- Figure descriptions use `vlm_describe`, independently configurable in Gateway
  (for example a Mistral vision-capable chat model). Describe visible labels,
  axes/units and uncertainty; retain an explicit AI-generated label. Descriptions
  alone cannot become graph concepts. Placeholder/alt text is not success.
- Reject explicit VLM output truncation and missing required OCR/figure work.
  Do not silently fall back to legacy flattened Office/PDF extraction.
- Bound figure descriptions using `VLM_CONCURRENCY` (default one per process),
  `VLM_IMAGE_TIMEOUT_SECONDS` (default 180 seconds including queue/download/model);
  stop scheduling
  after a failure. Process PDFs a page at a time and upload before advancing,
  rather than buffering all figure bytes. Count displayed/deduplicated image
  references, not the PDF resource dictionary. A page exceeding six crops or
  image-size limits uses a whole-page composite capped at 2.5 million pixels.
  Figure count alone no longer rejects an otherwise valid PDF. Gateway quotas
  remain authoritative for provider usage. Cache includes language and
  preprocessing version, with full image-content hashes. OCR uses two workers
  with a preflight cap of 60 pages/document. Budget overruns fail before OCR calls.

## Data and privacy

Existing AI PostgreSQL chunk text/hash/page columns remain the retrieval source;
no database migration or topic change is required. Qdrant document payloads gain
`preprocessing_version`, `block_type`, `heading_path`, `quality_flags` and the
original file's `source_sha256` (null for inline text without file bytes).
These are provenance hints, not calibrated confidence or human verification.
Persisted PostgreSQL rows do not yet carry region boxes or these new payload
fields, so UI region highlighting and a full immutable extraction manifest are
future work. Existing content/course ACLs still apply. Logs contain counts,
model IDs/names and file hashes, not page text, image bytes or credentials.

Mistral OCR is billed per page. The existing token-usage table records zero text
tokens for native OCR; provider `usage_info` remains in the in-memory response.
That table is not a complete OCR billing report. No provider calls are made by
catalog/bootstrap or by the mocked provider tests.

Gateway preflight treats typed `image_url` parts as visual inputs, not base64
prose. It reserves 4096 estimated context tokens per image and still counts text,
tool schemas and message metadata. This provider-independent allowance is a
heuristic, not exact image tokenization or billing; upstream context errors and
actual usage remain authoritative. Native `document_ocr` does not use chat token
preflight: its dedicated adapter enforces one inline image, allowed MIME/base64
and a 10 MiB decoded limit. Key selection, request/rate-limit handling and usage
logging still run normally. Raising the global text budget is unnecessary.

## Configuration and rollout

`DOCUMENT_OCR_MODE=auto` (default) uses native PDF layout first, native Mistral
OCR for scan/corrupt/ambiguous-table pages, and the existing vision transcription
fallback when native Gateway OCR is unavailable. `mistral` requests native OCR
for all nonblank PDF pages and does not substitute vision transcription on
failure. `VLM_ENABLED=false` continues to disable paid visual preprocessing;
documents requiring it fail rather than being reported as fully indexed.

Warm/bootstrap the new image and confirm `document_ocr` is bound to an enabled
Mistral OCR model with an active managed key. Keep vision-capable chat models
on `vlm_describe`. OCR models cannot be bound to chat or streamed. For vision
fallback, configure enough output allowance for a complete page (request up to
4096 tokens); normal figure descriptions request up to 1024 tokens.

Pilot on new/staging content IDs and compare original pages with excerpts,
table values, figures and citations. A full document index rebuild must re-read
the source through auto-index; `ReindexService.reindex_content_sync` only embeds
existing text and cannot repair a bad parse. The current force auto-index API
deletes old content data before queueing: retain a backup/staging copy and do not
bulk-force production courses as an initial acceptance test. Generation-swapped
publication is separate future work. Code rollback does not restore deleted data.

## Verification and limits

Tests use generated real PDF/DOCX/PPTX/XLSX fixtures and mocked provider HTTP:
table row/header integrity, merged spans, two columns, page provenance, vector
figure rendering, code isolation, VLM failure, Gateway key rotation, sanitized
provider errors and refusal of unresolved OCR placeholders. No paid-provider
accuracy benchmark has been performed. Borderless/irregular layouts still need
representative evaluation. Native PPTX charts require PDF export. Sheets over
1000 data rows require splitting rather than silently losing rows. Existing
vectors are unchanged until an explicit rebuild.

## References

- [PyMuPDF table extraction](https://pymupdf.readthedocs.io/en/latest/page.html)
- [Docling table-aware chunking](https://docling-project.github.io/docling/_generated/examples/hybrid_chunking/)
- [Mistral native OCR API](https://docs.mistral.ai/api/endpoint/ocr)
- [Mistral image annotations](https://docs.mistral.ai/studio/document-processing/annotations)
- [OmniDocBench parsing evaluation](https://github.com/opendatalab/OmniDocBench)
